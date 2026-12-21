//! Wake on a session file name change. Only the atomic file operations in
//! the protocol decide ownership and completion. On a filesystem without
//! notifications we fall back to bounded polling.
use std::{path::Path, thread, time::Duration};

pub(super) struct Watch(Option<native::Changes>);

impl Watch {
    pub fn new(dir: &Path) -> Self {
        Self(native::Changes::open(dir))
    }

    pub fn wait(&mut self, timeout: Duration) {
        if self.0.as_mut().is_some_and(|w| w.wait(timeout)) {
            return;
        }
        self.0 = None;
        thread::sleep(timeout.min(Duration::from_millis(8)));
    }
}

#[cfg(windows)]
#[allow(unsafe_code)]
mod native {
    use super::*;
    use std::{ffi::c_void, os::windows::ffi::OsStrExt};

    type Handle = *mut c_void;

    #[link(name = "kernel32")]
    unsafe extern "system" {
        fn FindFirstChangeNotificationW(path: *const u16, tree: i32, filter: u32) -> Handle;
        fn FindNextChangeNotification(handle: Handle) -> i32;
        fn FindCloseChangeNotification(handle: Handle) -> i32;
        fn WaitForSingleObject(handle: Handle, millis: u32) -> u32;
    }

    pub(super) struct Changes(Handle);

    impl Changes {
        pub fn open(dir: &Path) -> Option<Self> {
            const FILE_NOTIFY_CHANGE_FILE_NAME: u32 = 1;
            let path: Vec<u16> = dir.as_os_str().encode_wide().chain([0]).collect();
            // SAFETY: the path is NUL terminated for the duration of this call.
            let handle = unsafe {
                FindFirstChangeNotificationW(path.as_ptr(), 0, FILE_NOTIFY_CHANGE_FILE_NAME)
            };
            (handle as isize != -1).then(|| Self(handle))
        }

        pub fn wait(&mut self, timeout: Duration) -> bool {
            // SAFETY: we exclusively own this valid change notification.
            // Rearm before the caller checks the state again.
            unsafe {
                match WaitForSingleObject(self.0, timeout.as_millis() as u32) {
                    0 => FindNextChangeNotification(self.0) != 0,
                    258 => true, // WAIT_TIMEOUT
                    _ => false,
                }
            }
        }
    }

    impl Drop for Changes {
        fn drop(&mut self) {
            // SAFETY: one successful open, closed exactly once.
            unsafe { FindCloseChangeNotification(self.0) };
        }
    }
}

#[cfg(all(target_os = "linux", target_arch = "x86_64"))]
#[allow(unsafe_code)]
mod native {
    use super::*;
    use std::ffi::CString;
    use std::fs::File;
    use std::io::Read;
    use std::os::fd::{AsRawFd, FromRawFd};

    #[repr(C)]
    struct PollFd {
        fd: i32,
        events: i16,
        revents: i16,
    }

    unsafe extern "C" {
        fn inotify_init1(flags: i32) -> i32;
        fn inotify_add_watch(fd: i32, path: *const std::ffi::c_char, mask: u32) -> i32;
        fn poll(fds: *mut PollFd, count: usize, millis: i32) -> i32;
    }

    pub(super) struct Changes(File);

    impl Changes {
        pub fn open(dir: &Path) -> Option<Self> {
            let path = CString::new(dir.as_os_str().as_encoded_bytes()).ok()?;
            const IN_CLOEXEC: i32 = 0o2000000;
            const IN_NONBLOCK: i32 = 0o4000;
            // IN_MOVED_FROM, IN_MOVED_TO, IN_CREATE, IN_DELETE
            const NAMES: u32 = 0x40 | 0x80 | 0x100 | 0x200;
            // SAFETY: check for failure before taking ownership. The path
            // lives through registration. Dropping the fd removes the watch.
            unsafe {
                let fd = inotify_init1(IN_CLOEXEC | IN_NONBLOCK);
                if fd < 0 {
                    return None;
                }
                let file = File::from_raw_fd(fd);
                (inotify_add_watch(fd, path.as_ptr(), NAMES) >= 0).then_some(Self(file))
            }
        }

        pub fn wait(&mut self, timeout: Duration) -> bool {
            let mut pollfd = PollFd {
                fd: self.0.as_raw_fd(),
                events: 1, // POLLIN
                revents: 0,
            };
            // SAFETY: one writable pollfd with an open file descriptor.
            match unsafe { poll(&mut pollfd, 1, timeout.as_millis() as i32) } {
                0 => true,
                1 => matches!(self.0.read(&mut [0; 1024]), Ok(n) if n > 0),
                _ => false,
            }
        }
    }
}

#[cfg(not(any(windows, all(target_os = "linux", target_arch = "x86_64"))))]
mod native {
    use super::*;

    pub(super) struct Changes;
    impl Changes {
        pub fn open(_: &Path) -> Option<Self> {
            None
        }
        pub fn wait(&mut self, _: Duration) -> bool {
            false
        }
    }
}
