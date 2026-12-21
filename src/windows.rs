//! Cargo's parent can also have inheritable pipes, beyond our three standard
//! streams. Use CreateProcessW with bInheritHandles=FALSE so even those pipes
//! cannot keep a build waiting for the lifetime of the coordinator.
#![allow(unsafe_code)]
use std::{env, ffi::c_void, io, os::windows::ffi::OsStrExt, ptr::null_mut};

type Handle = *mut c_void;
use std::os::windows::io::{AsRawHandle, FromRawHandle, OwnedHandle};
pub(crate) struct Host(OwnedHandle);

impl Host {
    pub(crate) fn try_wait(&self) -> io::Result<Option<()>> {
        // SAFETY: the process handle is owned for the entire poll.
        match unsafe { WaitForSingleObject(self.0.as_raw_handle(), 0) } {
            0 => Ok(Some(())),
            258 => Ok(None),
            _ => Err(io::Error::last_os_error()),
        }
    }
}
#[repr(C)]
struct StartupInfo {
    size: u32,
    reserved: *mut u16,
    desktop: *mut u16,
    title: *mut u16,
    x: u32,
    y: u32,
    x_size: u32,
    y_size: u32,
    x_chars: u32,
    y_chars: u32,
    fill: u32,
    flags: u32,
    show: u16,
    reserved_size: u16,
    reserved_bytes: *mut u8,
    stdin: Handle,
    stdout: Handle,
    stderr: Handle,
}
#[repr(C)]
struct ProcessInfo {
    process: Handle,
    thread: Handle,
    pid: u32,
    tid: u32,
}

#[link(name = "kernel32")]
unsafe extern "system" {
    fn CreateProcessW(
        app: *const u16,
        command: *mut u16,
        proc_attr: Handle,
        thread_attr: Handle,
        inherit: i32,
        flags: u32,
        environment: Handle,
        cwd: *const u16,
        startup: *mut StartupInfo,
        info: *mut ProcessInfo,
    ) -> i32;
    fn CloseHandle(handle: Handle) -> i32;
    fn WaitForSingleObject(handle: Handle, timeout: u32) -> u32;
}

pub(super) fn launch() -> io::Result<()> {
    start(
        crate::runtime::wrapper()?,
        "cargo-skyforge --skyforge-broker",
        false,
    )
    .map(drop)
}

pub(crate) fn host(nonce: &str, args: &[std::ffi::OsString]) -> io::Result<Host> {
    let mut line = format!("skyforge --skyforge-host {nonce}");
    for arg in args {
        let token = arg
            .to_str()
            .filter(|s| {
                s.bytes()
                    .all(|b| b.is_ascii_alphanumeric() || matches!(b, b'-' | b'_'))
            })
            .ok_or_else(|| io::Error::other("invalid host argument"))?;
        line.push(' ');
        line.push_str(token);
    }
    start(env::current_exe()?, &line, true)
}

fn start(path: std::path::PathBuf, line: &str, inherit_cwd: bool) -> io::Result<Host> {
    const CREATE_NO_WINDOW: u32 = 0x08000000;
    const CREATE_BREAKAWAY_FROM_JOB: u32 = 0x01000000;
    let exe: Vec<u16> = path.as_os_str().encode_wide().chain([0]).collect();
    let cwd: Vec<u16> = env::var_os("SystemRoot")
        .unwrap_or_else(|| "C:\\Windows".into())
        .encode_wide()
        .chain([0])
        .collect();
    let mut startup = StartupInfo {
        size: std::mem::size_of::<StartupInfo>() as u32,
        // SAFETY: Every field is an integer or a nullable raw pointer.
        ..unsafe { std::mem::zeroed() }
    };
    // SAFETY: Only integers and nullable raw pointers.
    let mut info: ProcessInfo = unsafe { std::mem::zeroed() };
    for flags in [
        CREATE_NO_WINDOW | CREATE_BREAKAWAY_FROM_JOB,
        CREATE_NO_WINDOW,
    ] {
        let mut args: Vec<u16> = line.encode_utf16().chain([0]).collect();
        // SAFETY: the UTF-16 buffers are NUL-terminated and live throughout
        // the call. The command is writable. Both output structs use the
        // Win32 ABI. No handles are inherited by the child.
        let ok = unsafe {
            CreateProcessW(
                exe.as_ptr(),
                args.as_mut_ptr(),
                null_mut(),
                null_mut(),
                0,
                flags,
                null_mut(),
                if inherit_cwd {
                    std::ptr::null()
                } else {
                    cwd.as_ptr()
                },
                &mut startup,
                &mut info,
            )
        };
        if ok != 0 {
            // SAFETY: each successful creation transfers these two handles to us.
            unsafe {
                CloseHandle(info.thread);
                return Ok(Host(OwnedHandle::from_raw_handle(info.process)));
            }
        }
        let err = io::Error::last_os_error();
        if flags == CREATE_NO_WINDOW || err.kind() != io::ErrorKind::PermissionDenied {
            return Err(err);
        }
    }
    unreachable!()
}
