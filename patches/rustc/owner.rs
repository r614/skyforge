//! Hash an HIR owner with its definition and source span already in hand.
//! Keep the pinned compiler's StableHash implementations and hash order.
#![forbid(unsafe_code)]

use std::env;
use std::hash::Hash;
use std::ptr;
use std::sync::atomic::{AtomicBool, AtomicUsize, Ordering};

use rustc_attr_ir::Attribute;
use rustc_data_structures::fingerprint::Fingerprint;
use rustc_data_structures::sorted_map::SortedMap;
use rustc_data_structures::stable_hash::{
    RawDefId, RawSpan, StableHash, StableHashControls, StableHashCtxt, StableHasher,
};
use rustc_hir::def_id::LocalDefId;
use rustc_hir::{Body, ItemLocalId, OwnerNode};
use rustc_middle::hir::Hashes;
use rustc_middle::ich::StableHashState;
use rustc_middle::ty::TyCtxt;
use rustc_session::Session;
use rustc_span::{Pos, Span, SpanData};

// A session worker normally runs one compiler at a time. Match the session
// by address only and decline overlapping requests. No compiler data or
// references escape a call to hash_owner_nodes.
static ACTIVE: AtomicUsize = AtomicUsize::new(0);
static VERIFY: AtomicBool = AtomicBool::new(false);
static TRACE: AtomicBool = AtomicBool::new(false);
static OWNERS: AtomicUsize = AtomicUsize::new(0);
static DIRECT: AtomicUsize = AtomicUsize::new(0);
static FALLBACK: AtomicUsize = AtomicUsize::new(0);

pub struct Guard {
    verify: bool,
    trace: bool,
}

pub fn begin(sess: &Session) -> Option<Guard> {
    if !sess.opts.test
        || sess.opts.incremental.is_none()
        || sess.opts.unstable_opts.incremental_ignore_spans
    {
        return None;
    }
    let verify = match env::var("SKYFORGE_OWNER_HASH").as_deref() {
        Ok("verify") => true,
        Ok("reuse") => false,
        _ => return None,
    };
    let trace =
        env::var_os("SKYFORGE_TRACE").is_some() || env::var_os("SKYFORGE_SESSION_TRACE").is_some();
    ACTIVE
        .compare_exchange(
            0,
            ptr::from_ref(sess).addr(),
            Ordering::AcqRel,
            Ordering::Relaxed,
        )
        .ok()?;
    VERIFY.store(verify, Ordering::Relaxed);
    TRACE.store(trace, Ordering::Relaxed);
    Some(Guard { verify, trace })
}

impl Drop for Guard {
    fn drop(&mut self) {
        if self.trace {
            let owners = OWNERS.swap(0, Ordering::Relaxed);
            let direct = DIRECT.swap(0, Ordering::Relaxed);
            let fallback = FALLBACK.swap(0, Ordering::Relaxed);
            let verified = if self.verify { owners } else { 0 };
            eprintln!(
                "skyforge: measurements owners_hashed={owners} spans_direct={direct} spans_fallback={fallback} hashes_verified={verified}"
            );
        }
        ACTIVE.store(0, Ordering::Release);
    }
}

struct OwnerHash<'a> {
    inner: StableHashState<'a>,
    owner: LocalDefId,
    path_hash: Fingerprint,
    parent: SpanData,
    direct: usize,
    fallback: usize,
}

impl StableHashCtxt for OwnerHash<'_> {
    #[inline]
    fn stable_hash_span(&mut self, raw: RawSpan, hasher: &mut StableHasher) {
        let span = Span::from_raw_span(RawSpan(raw.0, raw.1, raw.2)).data_untracked();
        if !self.inner.stable_hash_controls().hash_spans
            || span.parent != Some(self.owner)
            || span.is_dummy()
            || !self.parent.contains(span)
        {
            self.fallback += 1;
            return self.inner.stable_hash_span(raw, hasher);
        }

        // rustc_middle/src/ich.rs, TAG_RELATIVE_SPAN. Hash both the
        // hygiene context and the parent even on the fast path.
        self.direct += 1;
        span.ctxt.stable_hash(self, hasher);
        span.parent.stable_hash(self, hasher);
        Hash::hash(&2u8, hasher);
        (span.lo - self.parent.lo)
            .to_u32()
            .stable_hash(self, hasher);
        (span.hi - self.parent.lo)
            .to_u32()
            .stable_hash(self, hasher);
    }

    #[inline]
    fn def_path_hash(&self, raw: RawDefId) -> Fingerprint {
        let owner = self.owner.to_def_id().to_raw_def_id();
        if raw.0 == owner.0 && raw.1 == owner.1 {
            self.path_hash
        } else {
            self.inner.def_path_hash(raw)
        }
    }

    #[inline]
    fn stable_hash_controls(&self) -> StableHashControls {
        self.inner.stable_hash_controls()
    }

    #[inline]
    fn assert_default_stable_hash_controls(&self, msg: &str) {
        self.inner.assert_default_stable_hash_controls(msg);
    }
}

pub(super) fn hash_owner_nodes(
    tcx: TyCtxt<'_>,
    node: OwnerNode<'_>,
    bodies: &SortedMap<ItemLocalId, &Body<'_>>,
    attrs: &SortedMap<ItemLocalId, &[Attribute]>,
    define_opaque: Option<&[(Span, LocalDefId)]>,
) -> Hashes {
    if ACTIVE.load(Ordering::Acquire) != ptr::from_ref(tcx.sess).addr() || !tcx.needs_hir_hash() {
        return tcx.hash_owner_nodes(node, bodies, attrs, define_opaque);
    }

    // Match TyCtxt::hash_owner_nodes in rustc_middle/src/hir/mod.rs.
    // The rest of OwnerInfo (including parenting and traits) is still
    // fingerprinted by PerOwnerLoweringState::into_owner_info as usual.
    let owner = node.def_id().def_id;
    let (hashes, direct, fallback) = tcx.with_stable_hashing_context(|inner| {
        let mut hcx = OwnerHash {
            owner,
            parent: tcx.source_span_untracked(owner).data_untracked(),
            path_hash: inner.def_path_hash(owner.to_def_id().to_raw_def_id()),
            inner,
            direct: 0,
            fallback: 0,
        };
        let mut hasher = StableHasher::new();
        node.stable_hash(&mut hcx, &mut hasher);
        bodies.stable_hash(&mut hcx, &mut hasher);
        let bodies_hash = Some(hasher.finish());

        let mut hasher = StableHasher::new();
        attrs.stable_hash(&mut hcx, &mut hasher);
        define_opaque.stable_hash(&mut hcx, &mut hasher);
        let attrs_hash = Some(hasher.finish());
        (
            Hashes {
                bodies_hash,
                attrs_hash,
            },
            hcx.direct,
            hcx.fallback,
        )
    });
    if VERIFY.load(Ordering::Relaxed) {
        let stock = tcx.hash_owner_nodes(node, bodies, attrs, define_opaque);
        assert_eq!(
            stock.bodies_hash, hashes.bodies_hash,
            "body hash for {owner:?}"
        );
        assert_eq!(
            stock.attrs_hash, hashes.attrs_hash,
            "attribute hash for {owner:?}"
        );
    }
    if TRACE.load(Ordering::Relaxed) {
        OWNERS.fetch_add(1, Ordering::Relaxed);
        DIRECT.fetch_add(direct, Ordering::Relaxed);
        FALLBACK.fetch_add(fallback, Ordering::Relaxed);
    }
    hashes
}
