//! Cumulative compiler process CPU across all threads, excluding subprocesses.
//! Take differences within one invocation. Workers can execute many requests
//! and LLVM can overlap query serialization on another thread.

pub fn report(phase: &str) {
    if let Some((user, kernel)) = sample() {
        eprintln!("skyforge: measurements user_{phase}_us={user} kernel_{phase}_us={kernel}");
    }
    #[cfg(target_os = "linux")]
    if matches!(phase, "prelink" | "end") {
        extern crate libc;
        // The compiler waits for the linker command and its children.
        // Differences exclude children reaped on previous requests.
        if let Some((user, kernel)) = usage(libc::RUSAGE_CHILDREN) {
            eprintln!(
                "skyforge: measurements children_{phase}_us={}",
                user + kernel
            );
        }
    }
    #[cfg(windows)]
    location(phase);
    #[cfg(target_os = "linux")]
    if let Some(bytes) = super::worker::retained() {
        eprintln!("skyforge: measurements anon_swap_{phase}_bytes={bytes}");
    }
}

// The logical processor is relative to its processor group. These are
// point samples of the calling thread, not a measure of CPU residency.
#[cfg(windows)]
#[allow(unsafe_code)]
fn location(phase: &str) {
    extern crate windows;
    use windows::Win32::System::Threading::{GetCurrentProcessorNumber, GetCurrentThreadId};
    // SAFETY: These calls have no arguments and only query the current thread.
    let (logical, thread) = unsafe { (GetCurrentProcessorNumber(), GetCurrentThreadId()) };
    eprintln!("skyforge: measurements logical_{phase}={logical} thread_{phase}={thread}");
}

#[cfg(windows)]
#[allow(unsafe_code)]
fn sample() -> Option<(u64, u64)> {
    extern crate windows;
    use windows::Win32::{
        Foundation::FILETIME,
        System::Threading::{GetCurrentProcess, GetProcessTimes},
    };
    let us = |time: FILETIME| {
        ((u64::from(time.dwHighDateTime) << 32) | u64::from(time.dwLowDateTime)) / 10
    };
    let mut user = FILETIME::default();
    let mut kernel = FILETIME::default();
    // SAFETY: The current process pseudo-handle is valid throughout the
    // call. Each output points to a distinct, initialized FILETIME.
    unsafe {
        GetProcessTimes(
            GetCurrentProcess(),
            &mut FILETIME::default(),
            &mut FILETIME::default(),
            &mut kernel,
            &mut user,
        )
        .ok()?;
    }
    Some((us(user), us(kernel)))
}

#[cfg(unix)]
fn sample() -> Option<(u64, u64)> {
    extern crate libc;
    usage(libc::RUSAGE_SELF)
}

#[cfg(unix)]
#[allow(unsafe_code)]
fn usage(who: std::ffi::c_int) -> Option<(u64, u64)> {
    extern crate libc;
    let mut value = std::mem::MaybeUninit::<libc::rusage>::uninit();
    // SAFETY: getrusage initializes the rusage output on success.
    let usage = unsafe {
        if libc::getrusage(who, value.as_mut_ptr()) != 0 {
            return None;
        }
        value.assume_init()
    };
    let us = |t: libc::timeval| t.tv_sec as u64 * 1_000_000 + t.tv_usec as u64;
    Some((us(usage.ru_utime), us(usage.ru_stime)))
}

#[cfg(not(any(windows, unix)))]
fn sample() -> Option<(u64, u64)> {
    None
}
