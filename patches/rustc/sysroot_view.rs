// Read the target standard library's standalone metadata through a
// guarded NTFS view. Only explicit persistent-worker trials retain mappings.
use rustc_data_structures::owned_slice::{OwnedSlice, slice_owned};
use rustc_session::Session;
use std::{
    env,
    sync::{
        Arc, OnceLock,
        atomic::{AtomicUsize, Ordering::Relaxed},
    },
    time::Instant,
};

include!("file_view.rs");

// Keep immutable mapped bytes only. No decoded metadata, crate numbers,
// query values or arena references can escape the owning rustc session.
struct Entry {
    path: std::path::PathBuf,
    id: (u64, [u8; 16]),
    resolved: Vec<u16>,
    bytes: OwnedSlice,
}

static PINNED: std::sync::Mutex<Vec<Entry>> = std::sync::Mutex::new(Vec::new());
const MAX_FILES: usize = 32;
const MAX_BYTES: usize = 32 * 1024 * 1024;

fn file_id(file: &File) -> Option<(u64, [u8; 16])> {
    use self::windows::Win32::Storage::FileSystem::{
        FILE_ID_INFO, FileIdInfo, GetFileInformationByHandleEx,
    };
    let mut id = FILE_ID_INFO::default();
    // SAFETY: the open file and the exact-sized output record are live
    // through the synchronous call. Never read the record on failure.
    unsafe {
        GetFileInformationByHandleEx(
            HANDLE(file.as_raw_handle()),
            FileIdInfo,
            (&raw mut id).cast(),
            std::mem::size_of_val(&id) as u32,
        )
    }
    .ok()?;
    Some((id.VolumeSerialNumber, id.FileId.Identifier))
}

fn retained(path: &Path, leaf: &str, directory: Arc<File>) -> Option<(OwnedSlice, bool)> {
    // Avoid serializing rustc metadata loads. Contending readers take the
    // normal path and cannot receive a partially published mapping.
    let mut entries = PINNED.try_lock().ok()?;
    let mut buf = [0; 1024];
    if let Some(entry) = entries
        .iter()
        .find(|item| item.path.as_os_str() == path.as_os_str())
    {
        // A parent or drive mapping might now lead elsewhere. Do not
        // bypass access checks, link checks or path resolution on hits.
        let file = File::options()
            .read(true)
            .share_mode(FILE_SHARE_READ.0)
            .custom_flags(FILE_FLAG_OPEN_REPARSE_POINT.0)
            .open(path)
            .ok()?;
        let meta = file.metadata().ok()?;
        if meta.is_file()
            && meta.file_attributes() & FILE_ATTRIBUTE_REPARSE_POINT.0 == 0
            && meta.len() == entry.bytes.len() as u64
            && file_id(&file)? == entry.id
            && resolved(&file, &mut buf)? == entry.resolved.as_slice()
        {
            return Some((entry.bytes.clone(), true));
        }
        return None;
    }
    if entries.len() == MAX_FILES {
        return None;
    }
    // Deny both write and delete for the lifetime of this mapping. The
    // global cache and every consumer share ownership of the exact View.
    let view = guarded(path, false, leaf, FILE_SHARE_READ.0, directory)?;
    let id = file_id(&view._file)?;
    let resolved = resolved(&view._file, &mut buf)?.to_vec();
    let bytes = slice_owned(view, |v| &v.data[..]);
    if bytes.len() <= MAX_BYTES - entries.iter().map(|e| e.bytes.len()).sum::<usize>() {
        entries.push(Entry {
            path: path.to_owned(),
            id,
            resolved,
            bytes: bytes.clone(),
        });
    }
    Some((bytes, false))
}

pub(crate) struct Policy {
    lib: Arc<Path>,
    directory: OnceLock<Option<Arc<File>>>,
    read: bool,
    verify: bool,
    retain: bool,
    trace: Option<Counts>,
}

impl Policy {
    pub(crate) fn new(sess: &Session) -> Option<Self> {
        if !sess.opts.test
            || sess.opts.incremental.is_none()
            || sess.opts.target_triple.tuple() != "x86_64-pc-windows-msvc"
        {
            return None;
        }
        let (read, verify) = match env::var("SKYFORGE_SYSROOT_VIEW").as_deref() {
            Ok("control") => (false, false),
            Ok("read") => (true, false),
            Ok("verify") => (true, true),
            _ => return None,
        };
        let trace = env::var_os("SKYFORGE_TRACE").is_some()
            || env::var_os("SKYFORGE_SESSION_TRACE").is_some();
        Some(Self {
            lib: sess.target_tlib_path.dir.clone(),
            directory: OnceLock::new(),
            read,
            verify,
            retain: read
                && !verify
                && sess.opts.sysroot.explicit.is_none()
                && env::var_os("SKYFORGE_SYSROOT_RETAIN").as_deref() == Some("1".as_ref())
                && env::args_os().nth(1).as_deref() == Some("--skyforge-worker-v1".as_ref()),
            trace: trace.then(Counts::default),
        })
    }

    pub(crate) fn load<E>(
        &self,
        path: &Path,
        stock: impl FnOnce() -> Result<OwnedSlice, E>,
    ) -> Result<OwnedSlice, E> {
        use self::windows::Win32::Storage::FileSystem::FILE_SHARE_DELETE;
        let Some(name) = path.file_name().and_then(|n| n.to_str()) else {
            return stock();
        };
        if path.parent() != Some(&*self.lib)
            || !name.starts_with("lib")
            || !name.ends_with(".rmeta")
        {
            return stock();
        }
        let start = self.trace.as_ref().map(|_| (private(), Instant::now()));
        let view = self
            .read
            .then(|| {
                // Every candidate here has the same parent. Pin it once
                // per CStore, but check both resolved handles on every
                // open. Each OwnedSlice keeps its own reference.
                let dir = self
                    .directory
                    .get_or_init(|| pin_parent(path).map(Arc::new));
                let dir = dir.as_ref()?;
                if self.retain {
                    if let Some((bytes, hit)) = retained(path, name, dir.clone()) {
                        if hit && let Some(c) = &self.trace {
                            c.reused.fetch_add(1, Relaxed);
                        }
                        return Some(bytes);
                    }
                }
                let share = FILE_SHARE_READ.0 | FILE_SHARE_DELETE.0;
                guarded(path, self.verify, name, share, dir.clone())
                    .map(|v| slice_owned(v, |v| &v.data[..]))
            })
            .flatten();
        let direct = view.is_some();
        let data = match view {
            Some(bytes) => bytes,
            None => stock()?,
        };
        if let (Some(c), Some((before, clock))) = (&self.trace, start) {
            c.us.fetch_add(clock.elapsed().as_micros() as usize, Relaxed);
            c.before.fetch_add(before, Relaxed);
            c.after.fetch_add(private(), Relaxed);
            c.files.fetch_add(1, Relaxed);
            c.bytes.fetch_add(data.len(), Relaxed);
            c.read.fetch_add(usize::from(direct), Relaxed);
            c.verified
                .fetch_add(usize::from(direct && self.verify), Relaxed);
            c.fallback
                .fetch_add(usize::from(self.read && !direct), Relaxed);
        }
        Ok(data)
    }
}

#[derive(Default)]
struct Counts {
    reused: AtomicUsize,
    files: AtomicUsize,
    read: AtomicUsize,
    verified: AtomicUsize,
    fallback: AtomicUsize,
    bytes: AtomicUsize,
    us: AtomicUsize,
    before: AtomicUsize,
    after: AtomicUsize,
}

impl Drop for Counts {
    fn drop(&mut self) {
        if *self.reused.get_mut() != 0 {
            eprintln!("skyforge: sysroot_mapping_hits={}", *self.reused.get_mut());
        }
        eprintln!(
            "skyforge: measurements sysroot_files={} sysroot_read={} sysroot_verified={} \
             sysroot_fallback={} sysroot_bytes={} sysroot_us={} sysroot_before={} sysroot_after={}",
            *self.files.get_mut(),
            *self.read.get_mut(),
            *self.verified.get_mut(),
            *self.fallback.get_mut(),
            *self.bytes.get_mut(),
            *self.us.get_mut(),
            *self.before.get_mut(),
            *self.after.get_mut(),
        );
    }
}
