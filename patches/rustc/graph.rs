//! Experiment for the pinned compiler. Never write into a live incremental
//! session. Retain one file only as a scratch buffer when rustc collects it.
use rustc_serialize::opaque::FileEncoder;
use rustc_session::Session;
use std::{
    env,
    fs::{self, File},
    io::{self, Read, Seek, SeekFrom, Write},
    os::windows::fs::{MetadataExt, OpenOptionsExt},
    path::{Path, PathBuf},
    sync::Mutex,
};

const SPARE: &str = "skyforge-spare-graph-v1";
const BLOCK: usize = 64 * 1024;
const SHARE_DELETE: u32 = 4;
const OPEN_REPARSE_POINT: u32 = 0x0020_0000;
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

// Called with rustc's exclusive lock, immediately before rustc removes the
// old directory. A racing compiler can use the spare only after the old
// name (and any checkpoint links) have disappeared.
pub(crate) fn retire(sess: &Session, dir: &Path) {
    if enabled(sess) {
        let file = dir.join("dep-graph.bin");
        if plain(&file) {
            let _ = fs::hard_link(&file, dir.parent().unwrap().join(SPARE));
        }
    }
}

fn plain(p: &Path) -> bool {
    p.symlink_metadata()
        .is_ok_and(|m| m.is_file() && m.file_attributes() & REPARSE_POINT == 0)
}

struct Writer {
    file: File,
    buffer: Vec<u8>,
    old_len: u64,
    position: u64,
    written: u64,
    error: Option<io::Error>,
    reference: Option<PathBuf>,
}

impl Writer {
    fn claim(path: &Path) -> io::Result<Option<Self>> {
        let work = path.parent().unwrap();
        let spare = work.parent().unwrap().join(SPARE);
        if !plain(&spare) {
            return Ok(None);
        }
        // Every compiler has a different new working directory. Move the
        // reservation before opening. No other claimant can get this name.
        let claim = work.join("skyforge-claim.bin");
        if claim.try_exists()? || fs::rename(spare, &claim).is_err() {
            return Ok(None);
        }
        // Deny other data handles and check the opened file, not just
        // the earlier path. rustc needs delete sharing for its late rename.
        let open = || {
            let file = File::options()
                .read(true)
                .write(true)
                .custom_flags(OPEN_REPARSE_POINT)
                .share_mode(SHARE_DELETE)
                .open(&claim)
                .ok()?;
            let m = file.metadata().ok()?;
            (m.is_file()
                && m.file_attributes() & REPARSE_POINT == 0
                && m.number_of_links() == Some(1))
            .then_some((file, m.len()))
        };
        let Some((file, old_len)) = open() else {
            // Do not truncate an alias, even on the fallback path.
            let _ = fs::remove_file(claim);
            return Ok(None);
        };
        if path.try_exists()? {
            return Err(io::Error::new(
                io::ErrorKind::AlreadyExists,
                "occupied graph stage",
            ));
        }
        if fs::rename(&claim, path).is_err() {
            drop(file);
            let _ = fs::remove_file(claim);
            return Ok(None);
        }
        Ok(Some(Self {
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
        if self.position < self.old_len {
            self.file.set_len(self.position)?;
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

pub(crate) fn encoder(sess: &Session, path: &Path) -> io::Result<FileEncoder<'static>> {
    if !enabled(sess) {
        return FileEncoder::new(path);
    }
    let mut slot = ACTIVE.lock().unwrap();
    assert!(slot.is_none());
    let Some(mut writer) = Writer::claim(path)? else {
        return FileEncoder::new(path);
    };
    // The pinned serializer's flush callback receives every byte, including
    // the trailer. In verification mode we also keep the unmodified stream.
    if env::var("SKYFORGE_GRAPH_WRITES").as_deref() == Ok("verify") {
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
