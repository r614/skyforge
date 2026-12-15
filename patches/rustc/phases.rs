//! Opt-in phase boundaries for the isolated compiler. No instrumented
//! query providers or changes to rustc's tracked command line.
use std::{
    sync::{
        OnceLock,
        atomic::{AtomicBool, AtomicU64, Ordering},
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

// Only native object staging in this driver. These counters cannot see
// LLVM's own writes, bitcode, the linker, or physical device traffic.
static INPUTS: AtomicBool = AtomicBool::new(false);
static HASHED: AtomicU64 = AtomicU64::new(0);
static HASH_BYTES: AtomicU64 = AtomicU64::new(0);
static COPIED: AtomicU64 = AtomicU64::new(0);
static COPY_BYTES: AtomicU64 = AtomicU64::new(0);
static LINKS: AtomicU64 = AtomicU64::new(0);
static ALIASES: AtomicU64 = AtomicU64::new(0);
static TRACE_FILES: AtomicBool = AtomicBool::new(false);
static SLOW_FILES: AtomicU64 = AtomicU64::new(0);

/// Attribute long waits to the call in progress, including time spent
/// off CPU. Scopes can nest. No file name or project content is logged.
#[inline]
pub fn timed<T>(kind: &'static str, op: impl FnOnce() -> T) -> T {
    if !TRACE_FILES.load(Ordering::Relaxed) {
        return op();
    }
    let clock = CLOCK.get().expect("file tracing after first phase");
    let start = clock.elapsed().as_micros();
    let result = op();
    let end = clock.elapsed().as_micros();
    if end.saturating_sub(start) >= 50_000 {
        report_file(kind, start, end);
    }
    result
}

#[cold]
#[allow(unsafe_code)]
fn report_file(kind: &str, start: u128, end: u128) {
    // SAFETY: GetCurrentThreadId has no preconditions.
    let thread = unsafe { GetCurrentThreadId() };
    SLOW_FILES.fetch_add(1, Ordering::Relaxed);
    eprintln!("skyforge: file {kind} thread={thread} start={start} end={end}");
}

pub enum Object {
    Hash(u64),
    Copy(u64),
    Link,
    Alias,
}

#[inline]
pub fn object(op: Object) {
    if !INPUTS.load(Ordering::Relaxed) {
        return;
    }
    let count = match op {
        Object::Hash(bytes) => {
            HASH_BYTES.fetch_add(bytes, Ordering::Relaxed);
            &HASHED
        }
        Object::Copy(bytes) => {
            COPY_BYTES.fetch_add(bytes, Ordering::Relaxed);
            &COPIED
        }
        Object::Link => &LINKS,
        Object::Alias => &ALIASES,
    };
    count.fetch_add(1, Ordering::Relaxed);
}

pub fn begin(test: bool) {
    let active = test && std::env::var_os("SKYFORGE_PHASE_PROFILE").is_some();
    ACTIVE.store(active, Ordering::Relaxed);
    let requested = active
        .then(|| std::env::var_os("SKYFORGE_INPUT_IO"))
        .flatten();
    let inputs = requested.is_some();
    INPUTS.store(inputs, Ordering::Relaxed);
    if inputs {
        // Each worker runs a single command at a time. A failed command
        // can miss the final marker, so reset on entry.
        for counter in [&HASHED, &HASH_BYTES, &COPIED, &COPY_BYTES, &LINKS, &ALIASES] {
            counter.store(0, Ordering::Relaxed);
        }
        SLOW_FILES.store(0, Ordering::Relaxed);
    }
    mark("parsed");
    TRACE_FILES.store(
        requested.as_deref() == Some("detail".as_ref()),
        Ordering::Relaxed,
    );
}

fn micros(t: FILETIME) -> u64 {
    (u64::from(t.dwHighDateTime) << 32 | u64::from(t.dwLowDateTime)) / 10
}

pub struct Task {
    us: u128,
    thread: u32,
    user: u64,
    kernel: u64,
}

/// Sample each worker on its own thread, once per group of native copies.
#[allow(unsafe_code)]
pub fn task() -> Option<Task> {
    if !ACTIVE.load(Ordering::Relaxed) {
        return None;
    }
    let us = CLOCK.get()?.elapsed().as_micros();
    let [mut created, mut exited, mut kernel, mut user] = [FILETIME::default(); 4];
    // SAFETY: the pseudo-handle refers to this thread and the four
    // initialized outputs are valid and disjoint for the call.
    let thread = unsafe {
        GetThreadTimes(
            GetCurrentThread(),
            &mut created,
            &mut exited,
            &mut kernel,
            &mut user,
        )
        .ok()?;
        GetCurrentThreadId()
    };
    Some(Task {
        us,
        thread,
        user: micros(user),
        kernel: micros(kernel),
    })
}

pub fn finish(start: Option<Task>, kind: &str, units: usize) {
    let Some(a) = start else { return };
    let Some(b) = task() else { return };
    if units == 0 || a.thread != b.thread {
        return;
    }
    eprintln!(
        "skyforge: task {kind} thread={} units={units} start={} end={} user={} kernel={}",
        a.thread,
        a.us,
        b.us,
        b.user - a.user,
        b.kernel - a.kernel
    );
}

/// Report cumulative counters. Process time includes concurrent LLVM
/// threads, while the calling thread can be waiting for the backend.
#[allow(unsafe_code)]
pub fn mark(phase: &str) {
    if !ACTIVE.load(Ordering::Relaxed) {
        return;
    }
    let elapsed = CLOCK.get_or_init(Instant::now).elapsed().as_micros();
    if phase == "linked" && INPUTS.swap(false, Ordering::Relaxed) {
        if TRACE_FILES.swap(false, Ordering::Relaxed) {
            eprintln!(
                "skyforge: measurements slow_files={}",
                SLOW_FILES.load(Ordering::Relaxed)
            );
        }
        eprintln!(
            "skyforge: measurements hashed_objects={} hashed_bytes={} copied_objects={} copied_bytes={} object_links={} alias_links={}",
            HASHED.load(Ordering::Relaxed),
            HASH_BYTES.load(Ordering::Relaxed),
            COPIED.load(Ordering::Relaxed),
            COPY_BYTES.load(Ordering::Relaxed),
            LINKS.load(Ordering::Relaxed),
            ALIASES.load(Ordering::Relaxed),
        );
    }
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
