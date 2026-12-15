//! Read the target standard library's standalone metadata through a
//! guarded NTFS view. One policy per CStore, no cross-session state.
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

pub(crate) struct Policy {
    lib: Arc<Path>,
    directory: OnceLock<Option<Arc<File>>>,
    read: bool,
    verify: bool,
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
                let share = FILE_SHARE_READ.0 | FILE_SHARE_DELETE.0;
                guarded(path, self.verify, name, share, dir.as_ref()?.clone())
            })
            .flatten();
        let direct = view.is_some();
        let data = match view {
            Some(view) => slice_owned(view, |v| &v.data[..]),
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
