//! Windows trace counters for the immediate child only. Process transfers
//! include cached and non-disk I/O. Each unavailable counter is omitted.
#![allow(unsafe_code)]
use std::{
    io,
    mem::size_of,
    os::windows::io::{AsRawHandle, RawHandle},
    process::{Command, ExitStatus},
};

#[repr(C)]
#[derive(Default)]
struct MemoryCounters {
    size: u32,
    page_faults: u32,
    peak_working_set: usize,
    working_set: usize,
    pool_and_pagefile: [usize; 6],
}

#[repr(C)]
#[derive(Default)]
struct IoCounters {
    operations: [u64; 3],
    read: u64,
    written: u64,
    other: u64,
}

#[repr(C)]
#[derive(Default)]
struct FileTime {
    low: u32,
    high: u32,
}

impl FileTime {
    fn ticks(self) -> u64 {
        (u64::from(self.high) << 32) | u64::from(self.low)
    }
}

#[link(name = "kernel32")]
unsafe extern "system" {
    fn GetSystemTimes(idle: *mut FileTime, kernel: *mut FileTime, user: *mut FileTime) -> i32;
    fn GlobalMemoryStatusEx(status: *mut MemoryStatus) -> i32;
    fn GetProcessTimes(
        process: RawHandle,
        created: *mut FileTime,
        exited: *mut FileTime,
        kernel: *mut FileTime,
        user: *mut FileTime,
    ) -> i32;
    fn K32GetProcessMemoryInfo(process: RawHandle, counters: *mut MemoryCounters, size: u32)
        -> i32;
    fn GetProcessIoCounters(process: RawHandle, counters: *mut IoCounters) -> i32;
}

#[repr(C)]
#[derive(Default)]
struct MemoryStatus {
    length: u32,
    load: u32,
    total: u64,
    available: u64,
    commit_limit: u64,
    commit_available: u64,
    remaining: [u64; 3],
}

// MEMORYSTATUSEX reports available physical pages and the commit
// headroom of this process. A Job limit can make the latter smaller.
pub fn memory() -> Option<[(u64, u64); 2]> {
    let mut memory = MemoryStatus {
        length: size_of::<MemoryStatus>() as u32,
        ..Default::default()
    };
    // SAFETY: memory is a writable MEMORYSTATUSEX with initialized length.
    if unsafe { GlobalMemoryStatusEx(&mut memory) } == 0 {
        return None;
    }
    Some([
        (memory.total, memory.available),
        (memory.commit_limit, memory.commit_available),
    ])
}

pub fn system() -> Option<(u64, u64, u64, u64)> {
    let mut idle = FileTime::default();
    let mut kernel = FileTime::default();
    let mut user = FileTime::default();
    let [(ram, free), _] = memory()?;
    // SAFETY: Each argument points to a distinct writable FILETIME.
    if unsafe { GetSystemTimes(&mut idle, &mut kernel, &mut user) } == 0 {
        return None;
    }
    // Kernel time includes idle time.
    Some((
        kernel.ticks().checked_add(user.ticks())?,
        idle.ticks(),
        ram,
        free,
    ))
}

pub fn sample(fields: &str, elapsed: std::time::Duration) -> Option<[u8; 16]> {
    let read = |prefix| {
        fields
            .split_whitespace()
            .find_map(|s| s.strip_prefix(prefix)?.parse::<u64>().ok())
    };
    let memory = read("peak_ws_bytes=")?;
    let cores = read("cpu_us=")?
        .saturating_mul(100)
        .checked_div(u64::try_from(elapsed.as_micros()).ok()?)?;
    let mut sample = [0; 16];
    sample[..8].copy_from_slice(&memory.to_be_bytes());
    sample[8..].copy_from_slice(&cores.to_be_bytes());
    Some(sample)
}

pub fn run(cmd: &mut Command) -> io::Result<(ExitStatus, String)> {
    let mut child = cmd.spawn()?;
    let status = child.wait()?;
    let handle = child.as_raw_handle();
    let mut fields = Vec::new();
    let mut created = FileTime::default();
    let mut exited = FileTime::default();
    let mut kernel = FileTime::default();
    let mut user = FileTime::default();
    let size = size_of::<MemoryCounters>() as u32;
    let mut memory = MemoryCounters {
        size,
        ..Default::default()
    };
    let mut io = IoCounters::default();
    // SAFETY: Child keeps its process handle open through these synchronous
    // calls. Each output is a live, uniquely borrowed Win32-compatible struct.
    unsafe {
        if GetProcessTimes(handle, &mut created, &mut exited, &mut kernel, &mut user) != 0 {
            // FILETIME counts 100 ns ticks summed over all threads.
            fields.push(format!("cpu_us={}", (kernel.ticks() + user.ticks()) / 10));
        }
        if K32GetProcessMemoryInfo(handle, &mut memory, size) != 0 {
            fields.push(format!("peak_ws_bytes={}", memory.peak_working_set));
        }
        if GetProcessIoCounters(handle, &mut io) != 0 {
            fields.push(format!(
                "io_read_bytes={} io_write_bytes={}",
                io.read, io.written
            ));
        }
    }
    Ok((status, fields.join(" ")))
}

#[test]
fn retains_failure_status_and_reports_child_usage() {
    let (status, fields) = run(Command::new("cmd.exe").args(["/d", "/c", "exit 17"])).unwrap();
    assert_eq!(status.code(), Some(17));
    for key in [
        "cpu_us=",
        "peak_ws_bytes=",
        "io_read_bytes=",
        "io_write_bytes=",
    ] {
        let value = fields
            .split_whitespace()
            .find_map(|f| f.strip_prefix(key))
            .and_then(|v| v.parse::<u64>().ok());
        assert!(value.is_some(), "{fields}");
        if key == "peak_ws_bytes=" {
            assert_ne!(value, Some(0), "{fields}");
        }
    }
}
