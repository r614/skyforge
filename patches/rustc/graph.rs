//! Experiment for the pinned compiler. Never write into a live incremental
//! session. Retain one file only as a scratch buffer when rustc collects it.
use rustc_serialize::opaque::FileEncoder;
use rustc_session::{IncrCompSession, Session, config::OutputType};
use std::{
    env,
    fs::{self, File},
    io::{self, Read, Seek, SeekFrom, Write},
    os::windows::fs::{MetadataExt, OpenOptionsExt},
    path::{Path, PathBuf},
    sync::{
        Mutex,
        atomic::{AtomicBool, Ordering},
    },
};

#[path = "causes.rs"]
pub mod causes;
#[path = "spare.rs"]
mod spare;
#[path = "window.rs"]
mod window;
const SPARE: &str = "skyforge-spare-graph-v2";
const BLOCK: usize = 64 * 1024;
const REPARSE_POINT: u32 = 0x400;
// A Skyforge worker runs a single compile at a time. The graph encoder
// may migrate between rustc threads. No lock crosses a process boundary.
static ACTIVE: Mutex<Option<Writer>> = Mutex::new(None);

fn enabled(sess: &Session) -> bool {
    sess.opts.test
        && matches!(
            env::var("SKYFORGE_GRAPH_WRITES").as_deref(),
            Ok("compare" | "verify")
        )
}

fn delta(sess: &Session) -> Option<window::Mode> {
    if !sess.opts.test {
        return None;
    }
    let mode = match env::var("SKYFORGE_GRAPH_DELTA").as_deref() {
        Ok("stream") => window::Mode::Stream,
        Ok("window") => window::Mode::Window,
        Ok("verify") => window::Mode::Verify,
        _ => return None,
    };
    eligible(sess).then_some(mode)
}

// Called with rustc's exclusive lock, immediately before rustc removes the
// old directory. A racing compiler can use the spare only after the old
// name (and any checkpoint links) have disappeared.
pub(crate) fn retire(sess: &Session, dir: &Path) {
    if enabled(sess) {
        let file = dir.join("dep-graph.bin");
        if plain(&file) {
            let _ = fs::hard_link(&file, dir.parent().unwrap().join(SPARE));
        }
    } else if delta(sess).is_some() {
        let _ = window::retire(dir);
    }
}

fn plain(p: &Path) -> bool {
    p.symlink_metadata()
        .is_ok_and(|m| m.is_file() && m.file_attributes() & REPARSE_POINT == 0)
}

struct Writer {
    // Drop any read-only view before releasing exclusive access to the
    // scratch file, including on early errors and unwinding.
    delta: Option<window::State>,
    file: File,
    buffer: Vec<u8>,
    old_len: u64,
    position: u64,
    written: u64,
    error: Option<io::Error>,
    reference: Option<PathBuf>,
}

impl Writer {
    fn claim(path: &Path, mode: Option<window::Mode>) -> io::Result<Option<Self>> {
        let work = path.parent().unwrap();
        let spare = work.parent().unwrap().join(SPARE);
        if path.try_exists()? {
            return Err(io::Error::new(
                io::ErrorKind::AlreadyExists,
                "occupied graph stage",
            ));
        }
        let mut delta = if let Some(mode) = mode {
            let Some(state) = window::State::reserve(path, mode)? else {
                return Ok(None);
            };
            Some(state)
        } else {
            None
        };
        let Some((file, old_len)) = spare::claim(&spare, path) else {
            return Ok(None);
        };
        if let Some(state) = &mut delta {
            state.claimed(&file, path, old_len)?;
        }
        Ok(Some(Self {
            delta,
            file,
            old_len,
            buffer: vec![0; BLOCK],
            position: 0,
            written: 0,
            error: None,
            reference: None,
        }))
    }

    fn accept(&mut self, bytes: &[u8]) -> io::Result<()> {
        let bytes = if let Some(state) = &mut self.delta {
            let consumed = state.accept(&mut self.file, &mut self.buffer, bytes)?;
            self.position += consumed as u64;
            &bytes[consumed..]
        } else {
            bytes
        };
        for part in bytes.chunks(BLOCK) {
            let at = self.position;
            let len = part.len() as u64;
            self.position += len;
            if self.position <= self.old_len {
                let old = &mut self.buffer[..part.len()];
                self.file.read_exact(old)?;
                if old == part {
                    continue;
                }
                self.file.seek(SeekFrom::Start(at))?;
            }
            self.file.write_all(part)?;
            self.written += len;
        }
        Ok(())
    }

    fn finish(mut self) -> io::Result<()> {
        if let Some(e) = self.error.take() {
            return Err(e);
        }
        if let Some(state) = &mut self.delta {
            self.written += state.finish(&mut self.file, &self.buffer)?;
        }
        if self.position < self.old_len {
            self.file.set_len(self.position)?;
        }
        if self.delta.is_some() {
            let meta = self.file.metadata()?;
            if meta.number_of_links() != Some(1) || meta.len() != self.position {
                return Err(io::Error::other("lost private graph scratch"));
            }
        }
        if let Some(reference) = &self.reference {
            self.file.rewind()?;
            let mut original = File::open(reference)?;
            if self.file.metadata()?.len() != original.metadata()?.len() {
                return Err(io::Error::other("graph length mismatch"));
            }
            let mut compare = vec![0; BLOCK];
            loop {
                let n = original.read(&mut compare)?;
                if n == 0 {
                    break;
                }
                let part = &mut self.buffer[..n];
                self.file.read_exact(part)?;
                if part != &compare[..n] {
                    return Err(io::Error::other("graph contents mismatch"));
                }
            }
            drop(original);
            fs::remove_file(reference)?;
        }
        if env::var_os("SKYFORGE_TRACE").is_some()
            || env::var_os("SKYFORGE_SESSION_TRACE").is_some()
        {
            eprintln!(
                "skyforge: measurements graph_bytes={} graph_written={} graph_verified={}",
                self.position,
                self.written,
                u8::from(self.reference.is_some())
            );
            if let Some(state) = &self.delta {
                state.report();
            }
        }
        Ok(())
    }
}

fn flush(bytes: &[u8]) {
    let mut slot = ACTIVE.lock().unwrap();
    let w = slot.as_mut().expect("missing graph writer");
    if w.error.is_none() {
        w.error = w.accept(bytes).err();
    }
}

// Keep the old finalized state for at most two admissions by default.
// An incompatible command or missing work product always takes the normal
// writer. A failed edit can consume a turn but can never publish a session.
static DEFERRED: Mutex<Option<(PathBuf, u8)>> = Mutex::new(None);
const MAGIC: &[u8] = b"SFCP0003";

// Only the patched MSVC driver can grant this after it has checked the
// link options and exclusively reserved the digest namespace. A matching
// environment variable alone must never enable the combination.
static DIGEST_LINK: AtomicBool = AtomicBool::new(false);
static NEEDS_BASELINE: AtomicBool = AtomicBool::new(false);

/// Allow deferred publication with content-named, restored linker inputs.
pub fn digest_link(granted: bool, new_session: bool) {
    NEEDS_BASELINE.store(new_session, Ordering::Relaxed);
    DIGEST_LINK.store(granted, Ordering::Relaxed);
}

/// Does this compilation hold the reservation for content-named inputs?
pub fn digest_reserved() -> bool {
    DIGEST_LINK.load(Ordering::Relaxed)
}

fn checkpoint(sess: &Session) -> bool {
    sess.opts.test && env::var("SKYFORGE_GRAPH_WRITES").as_deref() == Ok("checkpoint")
}

fn eligible(sess: &Session) -> bool {
    let digest = digest_reserved();
    // The sole incremental case distinguishes restored objects from new
    // LLVM output even when an edit brings back a much older timestamp.
    checkpoint(sess)
        && (env::var_os("SKYFORGE_MSVC_INCREMENTAL").is_none() || digest)
        && env::var_os("SKYFORGE_SEMANTIC_DIR").is_none()
        && env::var_os("LINK").is_none()
        && env::var_os("_LINK_").is_none()
        && sess.opts.target_triple.to_string() == "x86_64-pc-windows-msvc"
        && sess.target.is_like_msvc
        && !sess.link_dead_code()
        && sess.opts.unstable_opts.codegen_backend.is_none()
        && sess.opts.cg.linker_features == Default::default()
        && sess.opts.cg.linker.is_none()
        && sess.opts.cg.linker_flavor.is_none()
        && sess.opts.cg.link_args.iter().all(|s| {
            matches!(s.as_str(), "/MANIFEST:EMBED" | "/WX")
                || s.starts_with("/MANIFESTINPUT:")
                || (digest
                    && matches!(
                        s.as_str(),
                        "/OPT:NOREF,NOICF" | "/INCREMENTAL" | "/VERBOSE:INCR"
                    ))
        })
        && sess.opts.unstable_opts.pre_link_args.is_empty()
        && sess.opts.output_types.contains_key(&OutputType::Exe)
        && sess
            .opts
            .output_types
            .keys()
            .all(|k| matches!(k, OutputType::Exe | OutputType::DepInfo))
        && !sess.opts.cg.save_temps
        && !sess.opts.unstable_opts.no_link
}

// The pinned rustc writes a shortened base-36 timestamp, a random u32
// and a 128-bit crate hash. Never update a partial or foreign record.
fn finalized(name: &[u8]) -> bool {
    let mut words = name.split(|&b| b == b'-');
    words.next() == Some(b"s".as_slice())
        && [10, 7, 25].into_iter().all(|len| {
            words.next().is_some_and(|s| {
                s.len() == len
                    && s.iter()
                        .all(|b| b.is_ascii_lowercase() || b.is_ascii_digit())
            })
        })
        && words.next().is_none()
}

// Tiny, advisory admission counter beside the sessions. Never write
// into the last completed session. Windows sharing mode zero grants
// access immediately or fails. A busy, malformed or aliased file simply
// selects a full checkpoint. The token cannot grant a compiler cache hit.
fn counter(directory: &Path, publish: bool) -> Option<u8> {
    const OPEN_REPARSE_POINT: u32 = 0x0020_0000;
    let name = directory.file_name()?.to_str()?.as_bytes();
    if !finalized(name) {
        return None;
    }
    let session = match env::var("SKYFORGE_CHECKPOINT_SESSION") {
        Ok(tag) if tag.len() == 16 => u64::from_str_radix(&tag, 16).ok()?,
        Err(env::VarError::NotPresent) => 0, // direct compiler experiment
        _ => return None,
    }
    .to_le_bytes();
    // Changing policy starts a new baseline. Even when switching back,
    // the record must still identify the most recent finalized session.
    let (period, marker) = match env::var("SKYFORGE_CHECKPOINT_INTERVAL") {
        Err(env::VarError::NotPresent) => (3, "skyforge-checkpoint-v3"),
        // A durable comparison arm. Publish every eligible edit and
        // never read or update the advisory deferral counter.
        Ok(s) if s == "1" => return None,
        Ok(s) if s == "3" => (3, "skyforge-checkpoint-v3"),
        Ok(s) if s == "6" => (6, "skyforge-checkpoint-v3-6"),
        Ok(s) if s == "12" => (12, "skyforge-checkpoint-v3-12"),
        _ => return None,
    };
    let path = directory.parent()?.join(marker);
    let mut options = File::options();
    options
        .read(true)
        .write(true)
        .share_mode(0)
        .custom_flags(OPEN_REPARSE_POINT);
    let (mut file, fresh) = match options.open(&path) {
        Ok(file) => (file, false),
        Err(e) if publish && e.kind() == io::ErrorKind::NotFound => {
            (options.create_new(true).open(&path).ok()?, true)
        }
        Err(_) => return None,
    };
    let meta = file.metadata().ok()?;
    if !meta.is_file()
        || meta.file_attributes() & REPARSE_POINT != 0
        || meta.number_of_links() != Some(1)
    {
        return None;
    }
    let mut step = 0;
    let mut first = fresh;
    if !fresh {
        let len = usize::try_from(meta.len()).ok()?;
        if len != MAGIC.len() + 1 + session.len() + name.len() {
            return None;
        }
        let mut bytes = vec![0; len];
        file.read_exact(&mut bytes).ok()?;
        let (&count, saved) = bytes.strip_prefix(MAGIC)?.split_first()?;
        let (owner, previous) = saved.split_at(session.len());
        first = owner != session;
        if !(1..=period).contains(&count) || !finalized(previous) {
            return None;
        }
        if !publish {
            if previous != name || owner != session || count == period {
                return None;
            }
            step = count;
        }
    }
    // Limit the *first* interval only. Subsequent writes in the same
    // session get the full budget. This never increases the maximum
    // number of admissions and cannot authorize reading a checkpoint.
    if publish && first && env::var("SKYFORGE_CHECKPOINT_SPREAD").as_deref() == Ok("1") {
        step = (u64::from_le_bytes(session) % u64::from(period)) as u8;
    }
    file.rewind().ok()?;
    let record = [MAGIC, &[step + 1], &session, name].concat();
    file.write_all(&record).ok()?;
    Some(step)
}

// Only the compiler which published this complete baseline can grant
// deferrals from it. Switching to stock rustc forces a new checkpoint.
pub(crate) fn published(sess: &Session, directory: &Path) {
    if eligible(sess) {
        let _ = counter(directory, true);
    }
}

/// The result belongs to one locked working directory, not a compiler
/// thread. Membership cannot change between saving and finalizing.
pub fn deferred(incr: &IncrCompSession) -> bool {
    transient(&incr.new_session_directory)
}

/// Check an exact working directory during backend object materialization.
pub fn transient(dir: &Path) -> bool {
    DEFERRED
        .lock()
        .unwrap()
        .as_ref()
        .is_some_and(|(path, _)| path == dir)
}

pub(crate) fn discard(sess: &Session, incr: &IncrCompSession) -> bool {
    let mut slot = DEFERRED.lock().unwrap();
    let step = if slot
        .as_ref()
        .is_some_and(|(path, _)| path == &*incr.new_session_directory)
    {
        slot.take().unwrap().1
    } else {
        0
    };
    drop(slot);
    if checkpoint(sess)
        && (env::var_os("SKYFORGE_TRACE").is_some()
            || env::var_os("SKYFORGE_SESSION_TRACE").is_some())
    {
        eprintln!("skyforge: measurements checkpoint_step={step}");
    }
    step > 0
}

pub(crate) fn encoder(
    sess: &Session,
    path: &Path,
    warm: Option<&IncrCompSession>,
) -> io::Result<FileEncoder<'static>> {
    if let Some(incr) = warm
        && !NEEDS_BASELINE.load(Ordering::Relaxed)
        && eligible(sess)
    {
        let mut slot = DEFERRED.lock().unwrap();
        if slot.is_none()
            && let Some(old) = &incr.old_session_directory
            && let Some(step) = counter(old, false)
            && let Ok(sink) = FileEncoder::new(r"\\.\NUL")
        {
            *slot = Some((incr.new_session_directory.to_path_buf(), step));
            return Ok(sink);
        }
    }
    let mode = delta(sess);
    if mode.is_none() && !enabled(sess) {
        return FileEncoder::new(path);
    }
    let mut slot = ACTIVE.lock().unwrap();
    assert!(slot.is_none());
    let Some(mut writer) = Writer::claim(path, mode)? else {
        if mode.is_some() {
            window::unavailable();
        }
        return FileEncoder::new(path);
    };
    // The pinned serializer's flush callback receives every byte, including
    // the trailer. In verification mode we also keep the unmodified stream.
    if mode == Some(window::Mode::Verify)
        || env::var("SKYFORGE_GRAPH_WRITES").as_deref() == Ok("verify")
    {
        let reference = path.with_file_name("skyforge-reference.bin");
        File::create_new(&reference)?;
        writer.reference = Some(reference);
    }
    let output = writer
        .reference
        .as_deref()
        .unwrap_or_else(|| Path::new(r"\\.\NUL"));
    // FileEncoder borrows a mutable callback with a static lifetime.
    // A function item is zero-sized, so this allocates no heap storage.
    // finish() takes the file and buffer back out of ACTIVE.
    let file = FileEncoder::with_flush_strategy(output, Box::leak(Box::new(flush)))?;
    *slot = Some(writer);
    Ok(file)
}

/// Check delayed errors after the last graph bytes and before publication.
pub fn finish(sess: &Session) {
    let writer = ACTIVE.lock().unwrap().take();
    if let Some(w) = writer {
        if let Err(e) = w.finish() {
            sess.dcx()
                .fatal(format!("Skyforge graph write failed: {e}"));
        }
    }
}
