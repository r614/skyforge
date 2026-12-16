//! Reuse names from one local directory rustc would otherwise collect.
//!
//! The previous session, its lock, LLVM's selections and rustc's usual
//! publication remain authoritative. Never point a compiler write at a stale
//! hard link. Only assemble *after* codegen, out of freshly written files
//! and links separately proven to name the selected inputs. This assumes the
//! same trusted incremental root and compiler as ordinary rustc.
use crate::seed::{base36, directory, local_ntfs};
use rustc_session::{IncrCompSession, Session, config::Lto};
use std::{
    collections::{BTreeMap, BTreeSet},
    env,
    fs::{self, File, Metadata},
    io::{self, Read, Seek},
    os::windows::fs::{MetadataExt, OpenOptionsExt},
    path::{Path, PathBuf},
    sync::{
        Arc, OnceLock,
        atomic::{AtomicBool, AtomicUsize, Ordering},
    },
    time::Instant,
};

const SPARE: &str = "skyforge-retired-inputs-v1";
const CLAIM: &str = "skyforge-retired-inputs-v1.claim";
const OPEN_REPARSE_POINT: u32 = 0x0020_0000;
const DELETE_ON_CLOSE: u32 = 0x0400_0000;
const READ: u32 = 1;
type Move = fn(&Path, &Path) -> bool;

// Only the single-invocation driver may register. Do not retire any other
// compiler's checkpoint, or any working directory, on the GC path.
struct History {
    old: PathBuf,
    work: PathBuf,
    move_new: Move,
    pending: AtomicBool,
    published: AtomicBool,
    _parents: Vec<File>,
}
static HISTORY: OnceLock<History> = OnceLock::new();

impl History {
    fn spare(&self) -> PathBuf {
        self.work.with_file_name(SPARE)
    }

    // Never wait. One ephemeral name rather than a second uncollectable
    // staging directory. Windows closes this handle even on process exit.
    fn claim(&self) -> Option<File> {
        File::options()
            .write(true)
            .share_mode(0)
            .create_new(true)
            .custom_flags(OPEN_REPARSE_POINT | DELETE_ON_CLOSE)
            .open(self.work.with_file_name(CLAIM))
            .ok()
    }
}

fn plain(m: &Metadata) -> bool {
    m.is_file() && m.file_attributes() & super::REPARSE_POINT == 0 && !m.permissions().readonly()
}

// Bound and validate even unused entries. A crash can leave a partial
// scratch set with any subset of the known metadata files. No metadata
// from this directory is ever read into rustc or reused in a checkpoint.
fn inventory(path: &Path) -> Option<BTreeSet<String>> {
    let mut names = BTreeSet::new();
    for item in path.read_dir().ok()? {
        let entry = item.ok()?;
        let name = entry.file_name().into_string().ok()?;
        if names.len() >= 8192 || !plain(&entry.metadata().ok()?) {
            return None;
        }
        match name.as_str() {
            "dep-graph.bin"
            | "query-cache.bin"
            | "work-products.bin"
            | "thin-lto-past-keys.bin"
            | "skyforge-groups-v1.bin"
            | "skyforge-groups-v2.bin"
            | "skyforge-link-v1.bin"
            | "skyforge-lto-v1.bin"
            | "skyforge-candidate-v1.bin" => {}
            _ => {
                let (stem, ext) = name.split_once('.')?;
                if !base36(stem, 25) || !matches!(ext, "o" | "asm.o" | "pre-lto.bc") {
                    return None;
                }
            }
        }
        if !names.insert(name) {
            return None;
        }
    }
    Some(names)
}

fn open(path: &Path) -> Option<File> {
    File::options()
        .read(true)
        .share_mode(READ)
        .custom_flags(OPEN_REPARSE_POINT)
        .open(path)
        .ok()
}

fn identity(file: &File) -> Option<(u32, u64)> {
    identity_of(&file.metadata().ok()?)
}

fn identity_of(m: &Metadata) -> Option<(u32, u64)> {
    if !plain(m) || m.len() == 0 {
        return None;
    }
    Some((m.volume_serial_number()?, m.file_index()?))
}

/// One ephemeral reservation shared only by this compiler's backend jobs.
pub struct Slot {
    history: &'static History,
    files: BTreeMap<String, OnceLock<(File, File)>>,
    work: File,
    spare: File,
    _claim: File,
    missed: AtomicUsize,
    unify: Option<Unify>,
}

#[derive(Default)]
struct Unify {
    checked: AtomicUsize,
    linked: AtomicUsize,
    bytes: AtomicUsize,
}

fn ordinary_path(path: &Path) -> Option<&Path> {
    let raw = path.to_str()?;
    let path = Path::new(raw.strip_prefix(r"\\?\").unwrap_or(raw));
    path.is_absolute().then_some(path)
}

/// Consider a strictly local full checkpoint in the pinned bitcode driver.
pub fn begin(sess: &Session, incr: &IncrCompSession, move_new: Move) -> Option<Arc<Slot>> {
    if !super::eligible(sess)
        || super::deferred(incr)
        // HISTORY owns handles until process exit. A resident compiler
        // can run several independent requests in one process.
        || env::args_os().nth(1).as_deref() == Some(std::ffi::OsStr::new("--skyforge-worker-v1"))
        || sess.lto() != Lto::ThinLocal
        || sess.opts.unstable_opts.human_readable_cgu_names
        || env::var("SKYFORGE_RECYCLE_INPUTS").as_deref() != Ok("1")
        || env::var("SKYFORGE_BATCH_CGU").as_deref() != Ok("retain")
        || env::var_os("SKYFORGE_CGU_GROUPS").is_some()
        || env::var_os("SKYFORGE_OBJECT_STAGE").is_some_and(|v| v != "digest")
    {
        return None;
    }
    let old = incr.old_session_directory.as_deref()?;
    let work = &*incr.new_session_directory;
    let parent = work.parent()?;
    // rustc canonicalizes the crate directory. An original path through
    // a redirect must not gain access to the target's retired namespace.
    if ordinary_path(sess.opts.incremental.as_deref()?)? != ordinary_path(parent.parent()?)?
        || old.parent()? != parent
        || !super::finalized(old.file_name()?.to_str()?.as_bytes())
        || !work.file_name()?.to_str()?.ends_with("-working")
    {
        return None;
    }
    let mut parents = Vec::new();
    for dir in parent
        .ancestors()
        .collect::<Vec<_>>()
        .into_iter()
        .rev()
        .skip(1)
    {
        parents.push(directory(dir)?);
    }
    local_ntfs(parents.last()?)?;
    HISTORY
        .set(History {
            old: old.to_owned(),
            work: work.to_owned(),
            move_new,
            pending: false.into(),
            published: false.into(),
            _parents: parents,
        })
        .ok()?;
    // Even a first run without a spare may leave one after successful GC.
    let history = HISTORY.get()?;
    let claim = history.claim()?;
    let spare = directory(&history.spare())?;
    let slot = Slot {
        history,
        files: inventory(&history.spare())?
            .into_iter()
            .map(|name| (name, OnceLock::new()))
            .collect(),
        work: directory(work)?,
        spare,
        _claim: claim,
        missed: AtomicUsize::new(0),
        unify: (env::var("SKYFORGE_UNIFY_OBJECTS").as_deref() == Ok("1")).then(Unify::default),
    };
    Some(Arc::new(slot))
}

impl Slot {
    /// A rebuild can leave a byte-identical, now detached linker input.
    /// Link it into a *vacant* working slot only after LLVM selects the
    /// original and an exact comparison succeeds. Never relink an existing
    /// name or change the contents or attributes of either input.
    pub fn unify(
        &self,
        original: &mut File,
        dest: &Path,
        duplicate: Option<(&Path, (u32, u64))>,
    ) -> io::Result<bool> {
        let (Some(stats), Some((path, id))) = (&self.unify, duplicate) else {
            return Ok(false);
        };
        if dest.parent() != Some(self.history.work.as_path())
            || !dest
                .file_name()
                .and_then(|s| s.to_str())
                .and_then(|s| s.strip_suffix(".o"))
                .is_some_and(|s| base36(s, 25))
        {
            return Ok(false);
        }
        // Re-open without delete sharing. The pool guard keeps its
        // directory and the original file ID alive. Exclude a surviving
        // alias elsewhere, reparse points and read-only files.
        let Some(mut alias) = open(path) else {
            return Ok(false);
        };
        let Some(len) = exact_duplicate(original, &mut alias, id) else {
            return Ok(false);
        };
        stats.checked.fetch_add(1, Ordering::Relaxed);
        if fs::hard_link(path, dest).is_err() {
            return Ok(false);
        }
        // No fallback may overwrite a newly created name. A failed
        // postcondition aborts the compilation before publication.
        let linked = open(dest).and_then(|f| f.metadata().ok());
        if !linked.is_some_and(|m| {
            identity_of(&m) == Some(id) && m.number_of_links() == Some(2) && m.len() == len as u64
        }) {
            return Err(io::Error::other("failed to verify new checkpoint link"));
        }
        stats.linked.fetch_add(1, Ordering::Relaxed);
        stats.bytes.fetch_add(len, Ordering::Relaxed);
        Ok(true)
    }

    /// Called only for rustc-selected bitcode and LLVM-selected native copies.
    /// No path or name match authorizes reuse. Both non-reparse files remain
    /// open against writes and deletion through the end of the merge.
    pub fn keep(&self, source: &Path, dest: &Path, pinned: Option<File>) -> bool {
        if self.pin(source, dest, pinned).is_none() {
            self.missed.fetch_add(1, Ordering::Relaxed);
            return false;
        }
        // Arm suppression only when actually omitting the first file.
        // Registration, an empty batch or a failed claim cannot arm it.
        if !self.history.pending.load(Ordering::Relaxed) {
            self.history.pending.store(true, Ordering::Release);
        }
        true
    }

    fn pin(&self, source: &Path, dest: &Path, pinned: Option<File>) -> Option<()> {
        let leaf = source.file_name()?.to_str()?;
        let slot = self.files.get(leaf)?;
        let (stem, ext) = leaf.split_once('.')?;
        if !base36(stem, 25)
            || !matches!(ext, "o" | "pre-lto.bc")
            || source != self.history.old.join(leaf)
            || dest != self.history.work.join(leaf)
        {
            return None;
        }
        let original = pinned.or_else(|| open(source))?;
        let candidate = open(&self.history.spare().join(leaf))?;
        if identity(&original)? != identity(&candidate)? {
            return None;
        }
        assert!(
            slot.set((original, candidate)).is_ok(),
            "duplicate recycled input"
        );
        Some(())
    }

    // Failure here still leaves rustc's fresh outputs in place. Restore all
    // omitted links there using create-new semantics, never fs::copy.
    fn restore(&self) -> bool {
        self.files.iter().all(|(name, slot)| {
            slot.get().is_none()
                || fs::hard_link(self.history.old.join(name), self.history.work.join(name)).is_ok()
        })
    }

    fn prepare(&self, fresh: &BTreeSet<String>) -> Option<()> {
        let spare = self.history.spare();
        if !inventory(&spare)?.iter().eq(self.files.keys()) {
            return None;
        }
        for (name, slot) in &self.files {
            if slot.get().is_some() {
                if fresh.contains(name) {
                    return None;
                }
            } else {
                // Only unlink an unused scratch name. Never open it for writes,
                // reset permissions, or remove a directory recursively.
                fs::remove_file(spare.join(name)).ok()?;
            }
        }
        Some(())
    }

    // Neither scratch nor the new directory is a published rustc session.
    // The exclusive working lock and the claim remain live across this step.
    // After the first move, any failure means *no* publication.
    fn install(self, fresh: BTreeSet<String>, moved: &mut usize) -> bool {
        let h = self.history;
        let spare = h.spare();
        for name in &fresh {
            if !(h.move_new)(&h.work.join(name), &spare.join(name)) {
                return false;
            }
            *moved += 1;
        }
        let Some(mut actual) = inventory(&spare) else {
            return false;
        };
        for (name, slot) in &self.files {
            if slot.get().is_some() && !actual.remove(name) {
                return false;
            }
        }
        if actual != fresh {
            return false;
        }
        // NTFS can reject directory renames with open child handles. All
        // rustc writes to these names are over. Only the new index and
        // optional driver hints may still be written under vacant names.
        drop((self.files, self.work, self.spare));
        if fs::remove_dir(&h.work).is_err() {
            return false;
        }
        if !(h.move_new)(&spare, &h.work) {
            // Leave an ordinary unpublished working directory for rustc GC.
            // Its lock is still live. Never overwrite another occupant.
            let _ = fs::create_dir(&h.work);
            return false;
        }
        true
    }
}

// Only a rare file ID mismatch needs scratch buffers. Both files are
// pinned against writes and deletion for this entire operation.
#[inline(never)]
fn exact_duplicate(original: &mut File, alias: &mut File, id: (u32, u64)) -> Option<usize> {
    let meta = alias.metadata().ok()?;
    if identity_of(&meta)? != id
        || meta.number_of_links()? != 1
        || meta.len() > 64 << 20
        || original.metadata().ok()?.len() != meta.len()
    {
        return None;
    }
    original.rewind().ok()?;
    let len = meta.len() as usize;
    let (mut a, mut b) = ([0u8; 8192], [0u8; 8192]);
    let mut remaining = len;
    while remaining > 0 {
        let n = remaining.min(a.len());
        original.read_exact(&mut a[..n]).ok()?;
        alias.read_exact(&mut b[..n]).ok()?;
        if a[..n] != b[..n] {
            return None;
        }
        remaining -= n;
    }
    Some(len)
}

/// Finish exactly once after the LLVM coordinator and all copy jobs join.
pub fn finish(slot: Option<Arc<Slot>>) {
    if slot.is_none() && env::var("SKYFORGE_RECYCLE_INPUTS").as_deref() != Ok("1") {
        return;
    }
    let claimed = usize::from(slot.is_some());
    let (mut bitcode, mut objects) = (0usize, 0usize);
    let mut fallback = claimed == 0 && HISTORY.get().is_some();
    let mut discard = false;
    let mut joined = (0, 0, 0);
    let (mut merge_us, mut missed, mut moved) = (0u128, 0usize, 0usize);
    if let Some(slot) = slot {
        let started = Instant::now();
        let slot = Arc::try_unwrap(slot)
            .ok()
            .expect("recycle jobs still running");
        let history = slot.history;
        if let Some(stats) = &slot.unify {
            joined = (
                stats.checked.load(Ordering::Relaxed),
                stats.linked.load(Ordering::Relaxed),
                stats.bytes.load(Ordering::Relaxed),
            );
        }
        missed = slot.missed.load(Ordering::Relaxed);
        for (name, entry) in &slot.files {
            if entry.get().is_some() {
                if name.ends_with(".bc") {
                    bitcode += 1;
                } else {
                    objects += 1;
                }
            }
        }
        let ready = if bitcode + objects == 0 {
            true
        } else if let Some(fresh) = inventory(&history.work)
            && !fresh.contains("work-products.bin")
            && ["dep-graph.bin", "query-cache.bin", "thin-lto-past-keys.bin"]
                .iter()
                .all(|name| fresh.contains(*name))
        {
            if slot.prepare(&fresh).is_some() {
                slot.install(fresh, &mut moved)
            } else {
                fallback = true;
                slot.restore()
            }
        } else {
            false
        };
        merge_us = started.elapsed().as_micros();
        if ready {
            history.pending.store(false, Ordering::Release);
        } else {
            discard = true;
        }
        if fallback || discard {
            (bitcode, objects) = (0, 0);
        }
    }
    if env::var_os("SKYFORGE_TRACE").is_some() || env::var_os("SKYFORGE_SESSION_TRACE").is_some() {
        eprintln!(
            "skyforge: measurements recycle_claimed={claimed} recycled_bitcode={bitcode} recycled_objects={objects} recycle_fallback={} recycle_discard={} recycle_merge_us={merge_us} recycle_missed={missed} recycle_moved={moved}",
            u8::from(fallback),
            u8::from(discard)
        );
        // Count verified link operations. Only successful publication
        // makes the new names available to subsequent compilations.
        if env::var("SKYFORGE_UNIFY_OBJECTS").as_deref() == Ok("1") {
            let (checked, objects, bytes) = joined;
            eprintln!(
                "skyforge: measurements unify_checked={checked} unify_objects={objects} unify_bytes={bytes}"
            );
        }
    }
}

/// Never serialize a work-product index or publish an incomplete directory.
pub fn incomplete(incr: &IncrCompSession) -> bool {
    HISTORY
        .get()
        .is_some_and(|h| h.work == *incr.new_session_directory && h.pending.load(Ordering::Acquire))
}

pub(super) fn published(path: &Path) {
    if let Some(h) = HISTORY.get()
        && path.parent() == h.work.parent()
        && path != h.old
        && !h.pending.load(Ordering::Acquire)
    {
        h.published.store(true, Ordering::Release);
    }
}

// The caller holds rustc's exclusive collection lock and would delete this
// directory now. Move only a known previous session into a *vacant* slot.
// Keeping obsolete metadata would waste most of the checkpoint footprint.
// The optional graph writer has already taken its own link. It will
// reject that link until the old directory's name has been removed.
pub(crate) fn retire(path: &Path) -> bool {
    let Some(h) = HISTORY.get() else { return false };
    if path != h.old || !h.published.load(Ordering::Acquire) {
        return false;
    }
    let Some(_claim) = h.claim() else {
        return false;
    };
    let spare = h.spare();
    if !matches!(spare.symlink_metadata(), Err(e) if e.kind() == std::io::ErrorKind::NotFound) {
        return false;
    }
    let Some(dir) = directory(path) else {
        return false;
    };
    let Some(names) = inventory(path) else {
        return false;
    };
    drop(dir);
    if !(h.move_new)(path, &spare) {
        return false;
    }
    if let Some(_guard) = directory(&spare) {
        for name in names.into_iter().filter(|n| n.ends_with(".bin")) {
            let _ = fs::remove_file(spare.join(name));
        }
    }
    true
}
