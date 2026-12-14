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
#[cfg(windows)]
const MAX_RETAINED: usize = 64 * 1024 * 1024;
#[cfg(not(windows))]
const MAX_RETAINED: usize = 128 * 1024 * 1024;

// Count private commit on Windows: each compiler has a large mapping of the
// same shared driver DLL. Use rustc's RSS counter on other supported hosts.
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

#[cfg(not(windows))]
use rustc_data_structures::profiling::get_resident_set_size as retained;

// Framing relies on Cargo JSON, with no arbitrary output on stdout. Refuse
// response files, compiler probes, explicit dynamic dependencies, and inputs
// that could read our control pipe. The caller can dispatch them as usual.
fn eligible(args: &[String]) -> bool {
    // rustc expands response files even in the value position of an option.
    if !args.iter().any(|a| a == "--crate-name")
        || !args.iter().any(|a| a == "--out-dir")
        || args
            .iter()
            .skip(1)
            .any(|s| s == "-" || s.starts_with('@') || s.starts_with("-Z") || s.starts_with("-o"))
    {
        return false;
    }
    let mut json = false;
    let mut emit = false;
    let mut incremental = false;
    let mut unit = false;
    let mut flags = args.iter().skip(1).map(String::as_str);
    while let Some(flag) = flags.next() {
        let (key, value) = flag
            .split_once('=')
            .map_or((flag, None), |(k, v)| (k, Some(v)));
        let mut read = || value.or_else(|| flags.next());
        match key {
            "--error-format" => json = read() == Some("json"),
            "--emit" => {
                let Some(kinds) = read() else { return false };
                for kind in kinds.split(',') {
                    match kind {
                        "link" | "metadata" => emit = true,
                        "dep-info" => {}
                        _ => return false,
                    }
                }
            }
            "--crate-type" => {
                if !matches!(read(), Some("lib" | "rlib" | "bin")) {
                    return false;
                }
                unit = true;
            }
            "--test" => unit = true,
            "--extern" => {
                if !read().is_some_and(|s| {
                    s.contains('=') && (s.ends_with(".rlib") || s.ends_with(".rmeta"))
                }) {
                    return false;
                }
            }
            "incremental" | "-Cincremental" => incremental = value.is_some(),
            "--codegen" | "--print" | "--sysroot" | "--explain" | "--skyforge-link"
            | "--version" | "-V" | "--help" | "-h" | "--target" | "linker" | "-Clinker"
            | "llvm-args" | "-Cllvm-args" => return false,
            _ => {}
        }
    }
    json && emit && incremental && unit
}

// Each 'R' reruns the original invocation. Cargo drains both pipes until the
// NUL delimiter and matching status byte. JSON strings escape embedded NULs.
// A missing marker (e.g. ICE) must fail the request. Only 2 permits fallback.
pub fn serve(args: &[String], native: bool) -> io::Result<ExitCode> {
    let allowed = eligible(args);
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
            let bytes = retained();
            if env::var_os("SKYFORGE_TRACE").is_some() {
                let metric = if cfg!(windows) {
                    "private_bytes"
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
