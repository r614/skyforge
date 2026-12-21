//! One immutable Cargo compilation command per process. Each request gets
//! rustc's own scoped thread pool, session globals, TyCtxt and disk validation.
//! Never keep a compiler arena or a pointer-keyed MIR cache across requests.
//! LLVM options and rustc's jobserver are initialized only once, so the caller
//! must replace the process on an argv, cwd, environment or jobserver change.
use std::{
    env,
    io::{self, Read, Write},
    process::ExitCode,
};

// Only retain the worker between requests, and recycle it conservatively.
// The Cargo parent also drops idle processes by closing the control pipe.
const REQUESTS: usize = 32;
#[cfg(any(windows, target_os = "linux"))]
const MAX_RETAINED: usize = 64 * 1024 * 1024;
#[cfg(not(any(windows, target_os = "linux")))]
const MAX_RETAINED: usize = 128 * 1024 * 1024;

// The shared driver and LLVM images can dominate RSS. Charge private commit
// on Windows and anonymous resident pages plus swap on Linux.
#[cfg(windows)]
#[allow(unsafe_code)]
fn retained() -> Option<usize> {
    extern crate windows;
    use windows::Win32::System::{
        ProcessStatus::{K32GetProcessMemoryInfo, PROCESS_MEMORY_COUNTERS_EX},
        Threading::GetCurrentProcess,
    };
    let mut usage = PROCESS_MEMORY_COUNTERS_EX::default();
    let size = std::mem::size_of_val(&usage) as u32;
    // SAFETY: The pseudo-handle is valid for the current process. The API
    // accepts the extended struct through its prefix pointer and full size.
    // No other thread can access this buffer during the synchronous call.
    unsafe {
        K32GetProcessMemoryInfo(
            GetCurrentProcess(),
            std::ptr::from_mut(&mut usage).cast(),
            size,
        )
    }
    .as_bool()
    .then_some(usage.PrivateUsage)
}

#[cfg(target_os = "linux")]
fn retained() -> Option<usize> {
    // Reading status avoids walking every mapping at the end of each edit.
    // Require both counters, including a zero swap count, to retain a worker.
    let status = std::fs::read_to_string("/proc/self/status").ok()?;
    let kb = |name: &str| -> Option<usize> {
        let value = status.lines().find_map(|s| s.strip_prefix(name))?;
        value.strip_suffix(" kB")?.trim().parse().ok()
    };
    kb("RssAnon:")?
        .checked_add(kb("VmSwap:")?)?
        .checked_mul(1024)
}

#[cfg(not(any(windows, target_os = "linux")))]
use rustc_data_structures::profiling::get_resident_set_size as retained;

#[path = "eligibility.rs"]
mod eligibility;

// Return unused heap regions only between complete rustc invocations.
// This never evicts live pages or changes the process working set limits.
#[cfg(windows)]
#[allow(unsafe_code)]
fn release_free_pages() {
    use std::ffi::c_void;
    #[link(name = "kernel32")]
    extern "system" {
        fn HeapSetInformation(heap: *mut c_void, class: i32, info: *mut c_void, len: usize) -> i32;
    }
    // HEAP_OPTIMIZE_RESOURCES_INFORMATION, version 1 with no flags.
    let mut info = [1_u32, 0];
    // SAFETY: HeapOptimizeResources (3) accepts a null heap to trim all
    // process heaps. The mutable pair of DWORDs lives through the call.
    unsafe {
        HeapSetInformation(
            std::ptr::null_mut(),
            3,
            info.as_mut_ptr().cast(),
            std::mem::size_of_val(&info),
        );
    }
}

#[cfg(all(target_os = "linux", target_env = "gnu"))]
#[allow(unsafe_code)]
fn release_free_pages() {
    extern crate libc;
    // SAFETY: glibc's thread-safe trim only visits free allocator blocks.
    unsafe { libc::malloc_trim(0) };
}

// Each 'R' reruns the original invocation. Cargo drains both pipes until the
// NUL delimiter and matching status byte. JSON strings escape embedded NULs.
// A missing marker (e.g. ICE) must fail the request. Only 2 permits fallback.
pub fn serve(args: &[String], native: bool) -> io::Result<ExitCode> {
    let allowed = eligibility::eligible(&args[1..].iter().map(String::as_str).collect::<Vec<_>>());
    for request in 1..=REQUESTS {
        let mut byte = [0];
        if io::stdin().read(&mut byte)? == 0 {
            break;
        }
        if byte != *b"R" {
            return Ok(ExitCode::FAILURE);
        }
        let status = if !allowed {
            2
        } else {
            let (code, reusable) = super::compile(args, None, native, true);
            #[cfg(any(windows, all(target_os = "linux", target_env = "gnu")))]
            if reusable
                && request < REQUESTS
                && code == ExitCode::SUCCESS
                && env::var_os("SKYFORGE_TRIM_WORKERS").as_deref() == Some("1".as_ref())
            {
                release_free_pages();
            }
            let bytes = retained();
            if env::var_os("SKYFORGE_TRACE").is_some() {
                let metric = if cfg!(windows) {
                    "private_bytes"
                } else if cfg!(target_os = "linux") {
                    "anon_swap_bytes"
                } else {
                    "rss_bytes"
                };
                eprintln!(
                    "skyforge: worker request={request} {metric}={}",
                    bytes.unwrap_or_default()
                );
            }
            if code != ExitCode::SUCCESS {
                1
            } else if !reusable || request == REQUESTS || bytes.is_none_or(|n| n > MAX_RETAINED) {
                3
            } else {
                0
            }
        };
        io::stderr().write_all(&[0, status])?;
        io::stderr().flush()?;
        io::stdout().write_all(&[0, status])?;
        io::stdout().flush()?;
        if status != 0 {
            break;
        }
    }
    Ok(ExitCode::SUCCESS)
}
