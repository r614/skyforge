//! Avoid two read-only walks in the pinned lowering implementation.
//! Keep all syntax, resolver data and ownership inside each rustc session.
#![forbid(unsafe_code)]

use std::cell::Cell;
use std::env;
use std::ptr;
use std::sync::atomic::{AtomicBool, AtomicU64, AtomicUsize, Ordering};
use std::time::Instant;

use rustc_ast::mut_visit::{self, MutVisitor};
use rustc_ast::node_id::NodeMap;
use rustc_ast::visit::AssocCtxt;
use rustc_hir::def_id::LocalDefId;
use rustc_index::{Idx, IndexVec};
use rustc_middle::middle::resolve::{AstOwner, PerOwnerResolverData};
use rustc_middle::ty::TyCtxt;
use rustc_session::Session;

#[derive(Clone, Copy, PartialEq)]
enum Mode {
    Verify,
    Reuse,
}

fn mode(sess: &Session, key: &str) -> Option<Mode> {
    if !sess.opts.test || sess.opts.incremental.is_none() {
        return None;
    }
    match env::var(key).as_deref() {
        Ok("verify") => Some(Mode::Verify),
        Ok("reuse") => Some(Mode::Reuse),
        _ => None,
    }
}

fn tracing() -> bool {
    env::var_os("SKYFORGE_TRACE").is_some() || env::var_os("SKYFORGE_SESSION_TRACE").is_some()
}

// Only the current session may use the closure fast path. The address is
// compared, never dereferenced. Overlapping sessions use the stock finder.
static SESSION: AtomicUsize = AtomicUsize::new(0);
static REUSE: AtomicBool = AtomicBool::new(false);
static TRACE: AtomicBool = AtomicBool::new(false);
static SCANS: AtomicUsize = AtomicUsize::new(0);
static EMPTY: AtomicUsize = AtomicUsize::new(0);
static TIME: AtomicU64 = AtomicU64::new(0);

pub struct MoveGuard(());

pub fn begin(sess: &Session) -> Option<MoveGuard> {
    let mode = mode(sess, "SKYFORGE_MOVE_SCAN")?;
    // Reserve the slot before publishing a fully configured session.
    SESSION
        .compare_exchange(0, usize::MAX, Ordering::Acquire, Ordering::Relaxed)
        .ok()?;
    REUSE.store(mode == Mode::Reuse, Ordering::Relaxed);
    TRACE.store(tracing(), Ordering::Relaxed);
    SESSION.store(ptr::from_ref(sess).addr(), Ordering::Release);
    Some(MoveGuard(()))
}

impl Drop for MoveGuard {
    fn drop(&mut self) {
        if TRACE.load(Ordering::Relaxed) {
            let scans = SCANS.swap(0, Ordering::Relaxed);
            let empty = EMPTY.swap(0, Ordering::Relaxed);
            let ns = TIME.swap(0, Ordering::Relaxed);
            let (verified, skipped) = if REUSE.load(Ordering::Relaxed) {
                (0, empty)
            } else {
                (empty, 0)
            };
            eprintln!(
                "skyforge: measurements move_scans={scans} move_candidates={empty} move_verified={verified} move_skipped={skipped} move_scan_ns={ns}"
            );
        }
        SESSION.store(0, Ordering::Release);
    }
}

// The downstream helper returns the unchanged expression on this exact
// condition, regardless of what the finder saw in *nested* closures.
// Verification runs the stock finder and the stock empty-state return.
#[inline]
pub(super) fn scan<T>(sess: &Session, empty: bool, find: impl FnOnce() -> Vec<T>) -> Vec<T> {
    if SESSION.load(Ordering::Acquire) != ptr::from_ref(sess).addr() {
        return find();
    }
    let trace = TRACE.load(Ordering::Relaxed);
    if trace {
        SCANS.fetch_add(1, Ordering::Relaxed);
        if empty {
            EMPTY.fetch_add(1, Ordering::Relaxed);
        }
    }
    if empty && REUSE.load(Ordering::Relaxed) {
        return Vec::new();
    }
    let start = trace.then(Instant::now);
    let result = find();
    if let Some(start) = start {
        TIME.fetch_add(start.elapsed().as_nanos() as u64, Ordering::Relaxed);
    }
    result
}

// One byte per local definition, released before arena allocation. The
// only effects of Indexer's default walks are to index and replace nested
// owners. Never skip the item's own insertion or its dummy replacement.
const OWNER: u8 = 1;
const PARENT: u8 = 2;
const DEFERRED: u8 = 4;
const TRAIT_IMPL: u8 = 8;

pub(super) struct Plan {
    marks: Vec<Cell<u8>>,
    mode: Mode,
    start: Option<Instant>,
    walks: Cell<usize>,
    candidates: Cell<usize>,
    replaying: Cell<bool>,
}

impl Plan {
    pub(super) fn new(tcx: TyCtxt<'_>, owners: &NodeMap<PerOwnerResolverData<'_>>) -> Option<Self> {
        let mode = mode(tcx.sess, "SKYFORGE_LEAF_INDEX")?;
        // Keep rustc's original recovery order for malformed syntax.
        if tcx.dcx().has_errors_or_delayed_bugs().is_some() {
            return None;
        }
        let start = tracing().then(Instant::now);
        // Querying tcx.definitions() here would force analysis recursively.
        // Read the same local DefKeys as tcx.def_key, under one read guard.
        let defs = tcx.definitions_untracked();
        let n = defs.num_definitions();
        if n > 8 * 1024 * 1024 || owners.len() > n {
            return None;
        }
        let mut marks = Vec::new();
        marks.try_reserve_exact(n).ok()?;
        marks.resize(n, Cell::new(0u8));

        // Union of ancestor sets. Order does not matter. Follow non-owner
        // intermediates too (closures and anonymous constants, for example).
        let valid = owners.items().all(|(node, owner)| {
            let mut id = owner.def_id;
            let Some(slot) = marks.get(id.index()) else {
                return false;
            };
            if *node != owner.id || slot.get() & OWNER != 0 {
                return false;
            }
            slot.set(slot.get() | OWNER);
            while let Some(parent) = defs.def_key(id).parent {
                if parent.index() >= id.index() {
                    return false;
                }
                let parent_mark = &marks[parent.index()];
                if parent_mark.get() & PARENT != 0 {
                    return true;
                }
                parent_mark.set(parent_mark.get() | PARENT);
                id = LocalDefId {
                    local_def_index: parent,
                };
            }
            id.index() == 0
        });
        valid.then(|| Self {
            marks,
            mode,
            start,
            walks: Cell::new(0),
            candidates: Cell::new(0),
            replaying: Cell::new(false),
        })
    }

    pub(super) fn defer(&self, id: LocalDefId, of_trait: bool) -> bool {
        self.walks.set(self.walks.get() + 1);
        let mark = &self.marks[id.index()];
        if self.replaying.get() || mark.get() != OWNER {
            return false;
        }
        self.candidates.set(self.candidates.get() + 1);
        mark.set(OWNER | DEFERRED | if of_trait { TRAIT_IMPL } else { 0 });
        true
    }

    pub(super) fn complete(&self, index: &IndexVec<LocalDefId, AstOwner>) -> bool {
        self.marks.iter().enumerate().all(|(i, mark)| {
            mark.get() & OWNER == 0
                || !matches!(
                    index.get(LocalDefId::new(i)),
                    None | Some(AstOwner::NonOwner)
                )
        })
    }

    // If any resolver owner is missing, revisit *every* deferred subtree
    // with pruning disabled. The subtrees have not been mutated. Verification
    // exercises this same recovery path even with a complete first index.
    pub(super) fn finish(&self, complete: bool, mut replay: impl FnMut(LocalDefId, bool)) {
        let walks = self.walks.get();
        let candidates = self.candidates.get();
        let mut replayed = 0;
        let mut verified = 0;
        if self.mode == Mode::Verify || !complete {
            self.replaying.set(true);
            for (i, mark) in self.marks.iter().enumerate() {
                if mark.get() & DEFERRED != 0 {
                    let before = self.walks.get();
                    replay(LocalDefId::new(i), mark.get() & TRAIT_IMPL != 0);
                    replayed += 1;
                    if self.mode == Mode::Verify && self.walks.get() == before {
                        verified += 1;
                    }
                }
            }
        }
        if let Some(start) = self.start {
            eprintln!(
                "skyforge: measurements leaf_walks={walks} leaf_candidates={candidates} leaf_verified={verified} leaf_skipped={} leaf_replayed={replayed} leaf_complete={} leaf_index_ns={}",
                candidates - replayed,
                usize::from(complete),
                start.elapsed().as_nanos(),
            );
        }
    }
}

pub(super) fn walk(visitor: &mut impl MutVisitor, owner: &mut AstOwner, of_trait: bool) {
    match owner {
        AstOwner::Item(item) => mut_visit::walk_item(visitor, &mut **item),
        AstOwner::TraitItem(item) => {
            mut_visit::walk_assoc_item(visitor, &mut **item, AssocCtxt::Trait)
        }
        AstOwner::ImplItem(item) => {
            mut_visit::walk_assoc_item(visitor, &mut **item, AssocCtxt::Impl { of_trait })
        }
        AstOwner::ForeignItem(item) => mut_visit::walk_item(visitor, &mut **item),
        AstOwner::Crate(_) | AstOwner::NonOwner => unreachable!("only item walks are deferred"),
    }
}
