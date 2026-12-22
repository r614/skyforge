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
#[cfg(all(target_os = "linux", target_env = "gnu"))]
const TRIM_FLOOR: usize = 6 * 1024 * 1024;
#[cfg(windows)]
const TRIM_FLOOR: usize = 8 * 1024 * 1024;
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
pub(super) fn retained() -> Option<usize> {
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

// One policy per immutable worker command. Nothing is set in the
// project's environment, including the environment observed by env!().
#[cfg(any(windows, all(target_os = "linux", target_env = "gnu")))]
static TRIM_BEFORE_LINK: std::sync::atomic::AtomicBool = std::sync::atomic::AtomicBool::new(false);

#[cfg(any(windows, all(target_os = "linux", target_env = "gnu")))]
pub fn configure() {
    TRIM_BEFORE_LINK.store(
        env::var_os("SKYFORGE_TRIM_WORKERS").is_none_or(|v| v == "link"),
        std::sync::atomic::Ordering::Relaxed,
    );
    #[cfg(all(target_os = "linux", target_env = "gnu"))]
    configure_arenas();
}

#[cfg(all(target_os = "linux", target_env = "gnu"))]
#[allow(unsafe_code)]
fn configure_arenas() {
    extern crate libc;
    // glibc can create a new arena for every short-lived compiler
    // thread. Avoid serializing allocation in highly parallel workers.
    let single = match env::var_os("SKYFORGE_WORKER_ARENAS") {
        Some(value) => value == "1",
        None => std::thread::available_parallelism().is_ok_and(|n| n.get() <= 2),
    };
    if !single
        || [
            "MALLOC_ARENA_MAX",
            "MALLOC_ARENA_TEST",
            "GLIBC_TUNABLES",
            "LD_PRELOAD",
            "LD_AUDIT",
        ]
        .iter()
        .any(|name| env::var_os(name).is_some())
        || !std::fs::read_dir("/proc/self/task").is_ok_and(|mut tasks| {
            tasks.next().is_some_and(|t| t.is_ok()) && tasks.next().is_none()
        })
    {
        return;
    }
    // SAFETY: glibc documents mallopt as an initialization-only call.
    // This runs in the single entry thread before the signal handler,
    // rustc or LLVM can start any threads.
    let applied = unsafe { libc::mallopt(libc::M_ARENA_MAX, 1) };
    if env::var_os("SKYFORGE_TRACE").is_some() {
        eprintln!("skyforge: worker arena_limit_applied={applied}");
    }
}

#[cfg(any(windows, all(target_os = "linux", target_env = "gnu")))]
pub fn before_link() {
    // The global type context is gone. Return its free pages before
    // launching the external linker. A one-shot compiler never opts in.
    if TRIM_BEFORE_LINK.load(std::sync::atomic::Ordering::Relaxed) {
        release_free_pages();
    }
}

// Only return free allocator blocks. This never evicts live pages or
// changes the process working set limits.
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
    let probe = env::var_os("SKYFORGE_TRACE").map(|_| (retained(), std::time::Instant::now()));
    // SAFETY: HeapOptimizeResources (3) accepts a null heap to trim all
    // process heaps. The mutable pair of DWORDs lives through the call.
    let ok = unsafe {
        HeapSetInformation(
            std::ptr::null_mut(),
            3,
            info.as_mut_ptr().cast(),
            std::mem::size_of_val(&info),
        )
    };
    if let Some((before, start)) = probe {
        eprintln!(
            "skyforge: worker reclaim_us={} reclaim_ok={} before_bytes={} after_bytes={}",
            start.elapsed().as_micros(),
            u8::from(ok != 0),
            before.unwrap_or_default(),
            retained().unwrap_or_default()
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

// A test compiler can start before the kernel has stopped charging the
// just-exited library's anonymous pages. Limit this extra heap walk to
// the shorter outlined builds where the overlap showed up in the peak.
// Large heaps and explicit worker policies stay on their previous path.
#[cfg(all(skyforge_shared, target_os = "linux", target_env = "gnu"))]
pub fn finish_library(args: &[String]) {
    use super::library_marker::{BOTH, OUTLINE};
    if env::var_os("SKYFORGE_BACKEND_JOBS").as_deref() != Some("1".as_ref())
        || env::var_os("CARGO_PRIMARY_PACKAGE").as_deref() != Some("1".as_ref())
        || env::var_os("SKYFORGE_SESSION_DRIVER").as_deref() != Some("1".as_ref())
        || env::var_os("SKYFORGE_TRIM_WORKERS").is_some()
        || !args
            .windows(2)
            .any(|pair| pair[0] == "-C" && matches!(pair[1].as_str(), OUTLINE | BOTH))
    {
        return;
    }
    let Some(before) = retained().filter(|&n| n > TRIM_FLOOR && n <= MAX_RETAINED) else {
        return;
    };
    let start = env::var_os("SKYFORGE_TRACE").map(|_| std::time::Instant::now());
    release_free_pages();
    if let Some(start) = start {
        eprintln!(
            "skyforge: library trim_us={} before_bytes={} after_bytes={}",
            start.elapsed().as_micros(),
            before,
            retained().unwrap_or_default()
        );
    }
}

fn idle_usage(keep: bool) -> Option<usize> {
    #[cfg(any(windows, all(target_os = "linux", target_env = "gnu")))]
    if keep {
        match env::var_os("SKYFORGE_TRIM_WORKERS") {
            Some(mode) if mode == "1" || mode == "link" => release_free_pages(),
            None => {
                // Check the small-worker floor before walking the heap.
                let bytes = retained()?;
                if bytes <= TRIM_FLOOR {
                    return Some(bytes);
                }
                release_free_pages();
            }
            _ => {}
        }
    }
    #[cfg(not(any(windows, all(target_os = "linux", target_env = "gnu"))))]
    let _ = keep;
    retained()
}

fn retention_limit() -> usize {
    #[cfg(target_os = "linux")]
    if let Some(limit) = cargo_skyforge::worker_retention_limit() {
        return limit.min(MAX_RETAINED as u64) as usize;
    }
    MAX_RETAINED
}

fn compile(args: &[String], native: bool, request: usize) -> u8 {
    let (code, reusable) = super::compile(args, None, native, true);
    let keep = reusable && request < REQUESTS && code == ExitCode::SUCCESS;
    let limit = if keep { retention_limit() } else { 0 };
    let bytes = idle_usage(limit > 0);
    if env::var_os("SKYFORGE_TRACE").is_some() {
        let metric = if cfg!(windows) {
            "private_bytes"
        } else if cfg!(target_os = "linux") {
            "anon_swap_bytes"
        } else {
            "rss_bytes"
        };
        eprintln!(
            "skyforge: worker request={request} {metric}={} worker_limit_bytes={limit}",
            bytes.unwrap_or_default()
        );
    }
    if code != ExitCode::SUCCESS {
        1
    } else if limit == 0 || bytes.is_none_or(|n| n > limit) {
        3
    } else {
        0
    }
}

// Each 'R' reruns the original invocation. Cargo drains both pipes until the
// NUL delimiter and matching status byte. JSON strings escape embedded NULs.
// A missing marker (e.g. ICE) must fail the request. Only 2 permits fallback.
pub fn serve(args: &[String], native: bool, capture: Option<&str>) -> io::Result<ExitCode> {
    if let Some(leaf) = capture {
        if !eligibility::captured_test(&args[1..].iter().map(String::as_str).collect::<Vec<_>>()) {
            return Ok(ExitCode::FAILURE);
        }
        #[cfg(skyforge_shared)]
        return captured(args, native, leaf);
        #[cfg(not(skyforge_shared))]
        return Err(io::Error::other(format!("unsupported worker {leaf}")));
    }
    let allowed = eligibility::eligible(&args[1..].iter().map(String::as_str).collect::<Vec<_>>());
    for request in 1..=REQUESTS {
        let mut byte = [0];
        if io::stdin().read(&mut byte)? == 0 {
            break;
        }
        if byte != *b"R" {
            return Ok(ExitCode::FAILURE);
        }
        let status = if allowed {
            compile(args, native, request)
        } else {
            2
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

// A final test can have procedural macros in its dependency graph even
// when rustc never loads one. Keep all control traffic off standard I/O.
// The parent supplied stdin from the null device and captures both output
// streams. The compiler retires after an actual macro-only dependency.
#[cfg(skyforge_shared)]
fn captured(args: &[String], native: bool, leaf: &str) -> io::Result<ExitCode> {
    use std::{
        fs,
        path::PathBuf,
        time::{Duration, Instant},
    };
    let Some(root) = env::var_os("SKYFORGE_INTERNAL_READY") else {
        return Ok(ExitCode::FAILURE);
    };
    if !leaf.starts_with("test-") || !leaf.bytes().all(|b| b.is_ascii_alphanumeric() || b == b'-') {
        return Ok(ExitCode::FAILURE);
    }
    let dir = PathBuf::from(root).join(leaf);
    let idle = dir.join("idle");
    let request = dir.join("request");
    let stop = dir.join("stop");
    let mut changes = cargo_skyforge::SessionWatch::new(&dir);
    fs::File::create_new(&idle)?;
    for cycle in 1..=REQUESTS {
        let start = Instant::now();
        while !request.try_exists()? {
            if stop.try_exists()? || start.elapsed() >= Duration::from_secs(20) {
                match fs::remove_file(&idle) {
                    Ok(()) => return Ok(ExitCode::SUCCESS),
                    Err(_) if request.try_exists()? => break,
                    Err(e) => return Err(e),
                }
            }
            changes.wait(Duration::from_millis(500));
        }
        let status = compile(args, native, cycle);
        io::stderr().flush()?;
        io::stdout().flush()?;
        let next = match status {
            0 => &idle,
            1 => &dir.join("failed"),
            3 => &dir.join("retire"),
            _ => unreachable!(),
        };
        fs::rename(&request, next)?;
        if status != 0 {
            break;
        }
    }
    Ok(ExitCode::SUCCESS)
}
