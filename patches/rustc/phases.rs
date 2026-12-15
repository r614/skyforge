//! Opt-in phase boundaries for the isolated compiler. No instrumented
//! query providers or changes to rustc's tracked command line.
use std::{
    sync::{
        OnceLock,
        atomic::{AtomicBool, Ordering},
    },
    time::Instant,
};
use windows::Win32::{
    Foundation::FILETIME,
    System::{
        ProcessStatus::{K32GetProcessMemoryInfo, PROCESS_MEMORY_COUNTERS_EX},
        Threading::{
            GetCurrentProcess, GetCurrentProcessorNumber, GetCurrentThread, GetCurrentThreadId,
            GetProcessTimes, GetThreadTimes,
        },
    },
};

static ACTIVE: AtomicBool = AtomicBool::new(false);
static CLOCK: OnceLock<Instant> = OnceLock::new();

pub fn begin(test: bool) {
    ACTIVE.store(
        test && std::env::var_os("SKYFORGE_PHASE_PROFILE").is_some(),
        Ordering::Relaxed,
    );
    mark("parsed");
}

fn micros(t: FILETIME) -> u64 {
    (u64::from(t.dwHighDateTime) << 32 | u64::from(t.dwLowDateTime)) / 10
}

/// Report cumulative counters. Process time includes concurrent LLVM
/// threads, while the calling thread can be waiting for the backend.
#[allow(unsafe_code)]
pub fn mark(phase: &str) {
    if !ACTIVE.load(Ordering::Relaxed) {
        return;
    }
    let elapsed = CLOCK.get_or_init(Instant::now).elapsed().as_micros();
    let mut mem = PROCESS_MEMORY_COUNTERS_EX::default();
    let size = size_of_val(&mem) as u32;
    mem.cb = size;
    let [
        mut created,
        mut exited,
        mut user,
        mut kernel,
        mut local_user,
        mut local_kernel,
    ] = [FILETIME::default(); 6];
    // SAFETY: The pseudo-handles are valid in this thread. Each API
    // writes only its own distinct, initialized outputs. The extended
    // memory structure has the required base prefix and explicit size.
    let (thread, core) = unsafe {
        let process = GetCurrentProcess();
        if GetProcessTimes(process, &mut created, &mut exited, &mut kernel, &mut user).is_err()
            || GetThreadTimes(
                GetCurrentThread(),
                &mut created,
                &mut exited,
                &mut local_kernel,
                &mut local_user,
            )
            .is_err()
            || !K32GetProcessMemoryInfo(process, (&raw mut mem).cast(), size).as_bool()
        {
            return;
        }
        (GetCurrentThreadId(), GetCurrentProcessorNumber())
    };
    eprintln!(
        "skyforge: phase {phase} us={elapsed} user={} kernel={} thread={thread} core={core} local_user={} local_kernel={} private={} resident={} faults={}",
        micros(user),
        micros(kernel),
        micros(local_user),
        micros(local_kernel),
        mem.PrivateUsage,
        mem.WorkingSetSize,
        mem.PageFaultCount
    );
}
