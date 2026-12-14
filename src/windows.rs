//! Cargo's parent can also have inheritable pipes, beyond our three standard
//! streams. Use CreateProcessW with bInheritHandles=FALSE so even those pipes
//! cannot keep a build waiting for the lifetime of the coordinator.
#![allow(unsafe_code)]
use std::{env, ffi::c_void, io, os::windows::ffi::OsStrExt, ptr::null_mut};

type Handle = *mut c_void;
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
}

pub(super) fn launch() -> io::Result<()> {
    const CREATE_NO_WINDOW: u32 = 0x08000000;
    const CREATE_BREAKAWAY_FROM_JOB: u32 = 0x01000000;
    let exe: Vec<u16> = crate::runtime::wrapper()?
        .as_os_str()
        .encode_wide()
        .chain([0])
        .collect();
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
        let mut args: Vec<u16> = "cargo-skyforge --skyforge-broker\0"
            .encode_utf16()
            .collect();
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
                cwd.as_ptr(),
                &mut startup,
                &mut info,
            )
        };
        if ok != 0 {
            // SAFETY: each successful creation transfers these two handles to us.
            unsafe {
                CloseHandle(info.thread);
                CloseHandle(info.process);
            }
            return Ok(());
        }
        let err = io::Error::last_os_error();
        if flags == CREATE_NO_WINDOW || err.kind() != io::ErrorKind::PermissionDenied {
            return Err(err);
        }
    }
    unreachable!()
}
