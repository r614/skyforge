//! Local admission control. No command line, source, or compiler output crosses the socket.
use crate::protocol::*;
use std::{
    cmp, env,
    io::{self, Read, Write},
    net::{Ipv4Addr, SocketAddrV4, TcpListener, TcpStream},
    process,
    sync::{
        atomic::{AtomicUsize, Ordering},
        mpsc::{self, RecvTimeoutError, Sender},
    },
    thread,
    time::{Duration, Instant},
};

const MAX_CLIENTS: usize = 1024;
static DROPPED: AtomicUsize = AtomicUsize::new(0);
fn setting(name: &str, default: usize, max: usize) -> io::Result<usize> {
    let Some(value) = env::var_os(name) else {
        return Ok(default);
    };
    value
        .to_str()
        .and_then(|v| v.parse().ok())
        .filter(|v| (1..=max).contains(v))
        .ok_or_else(|| {
            io::Error::new(
                io::ErrorKind::InvalidInput,
                format!("{name} must be in 1..={max}"),
            )
        })
}

fn address() -> io::Result<SocketAddrV4> {
    Ok(SocketAddrV4::new(
        Ipv4Addr::LOCALHOST,
        setting("SKYFORGE_PORT", 39627, 65535)? as u16,
    ))
}

pub fn limit() -> io::Result<usize> {
    let cores = thread::available_parallelism().map_or(1, usize::from);
    setting("SKYFORGE_JOBS", cores.div_ceil(2).min(256), 256)
}

// The prepared driver takes a separate lease only for the actual link.
// On larger Windows machines, two slots serialize the end of a warm wave.
// Keep the conservative whole-job limit for the ordinary wrapper.
fn session_links(cores: usize) -> usize {
    (cores / 4).clamp(2, 5)
}

// The wrapper holds a link slot for the entire compiler invocation.
// Avoid serializing a third warm test build on roomy MSVC hosts.
#[cfg(any(windows, test))]
fn wrapper_links(cores: usize, available: u64) -> usize {
    if cores >= 16 && available >= 16 * 1024 * 1024 * 1024 {
        3
    } else {
        2
    }
}

fn connect(timeout_ms: u64) -> io::Result<TcpStream> {
    let s = TcpStream::connect_timeout(&address()?.into(), Duration::from_millis(timeout_ms))?;
    s.set_nodelay(true)?;
    s.set_read_timeout(Some(HANDSHAKE))?;
    s.set_write_timeout(Some(HANDSHAKE))?;
    Ok(s)
}

#[cfg(windows)]
#[path = "windows.rs"]
pub(crate) mod windows;
#[cfg(windows)]
use windows::launch;
#[cfg(not(windows))]
fn launch() -> io::Result<()> {
    use std::process::{Command, Stdio};
    let mut command = Command::new(crate::runtime::wrapper()?);
    command
        .arg("--skyforge-broker")
        .stdin(Stdio::null())
        .stdout(Stdio::null())
        .stderr(Stdio::null());
    // Keep the coordinator independent of the worktree and jobserver settings.
    command
        .env_remove("CARGO_MAKEFLAGS")
        .env_remove("MAKEFLAGS");
    #[cfg(unix)]
    {
        use std::os::unix::process::CommandExt;
        command.current_dir("/").process_group(0);
    }
    let mut child = command.spawn()?;
    thread::spawn(move || {
        let _ = child.wait();
    });
    Ok(())
}

pub fn status() -> io::Result<()> {
    let mut s = match connect(250) {
        Ok(s) => s,
        Err(e)
            if matches!(
                e.kind(),
                io::ErrorKind::ConnectionRefused | io::ErrorKind::TimedOut
            ) =>
        {
            println!("skyforge stopped");
            return Ok(());
        }
        Err(e) => return Err(e),
    };
    request(&mut s, b'S', 0, 0)?;
    let mut line = String::new();
    s.take(512).read_to_string(&mut line)?;
    if !line.bytes().all(|v| v.is_ascii_graphic() || v == b' ') {
        return Err(io::Error::other("bad status"));
    }
    println!("{line}");
    Ok(())
}

// Holding this stream is the lease. EOF releases the slot even after a crash.
pub fn acquire(owner: u64, key: u64, heavy: bool, seed: bool) -> io::Result<TcpStream> {
    acquire_cost(owner, key, heavy, seed, 0)
}

pub fn cost_key(args: &[std::ffi::OsString]) -> u64 {
    if !cfg!(windows)
        || env::var_os("SKYFORGE_COSTS").as_deref() != Some("1".as_ref())
        || env::var_os("SKYFORGE_ADAPTIVE").as_deref() != Some("1".as_ref())
    {
        return 0;
    }
    crate::fingerprint((
        crate::value(args, "--crate-name"),
        env::var_os("CARGO_PKG_VERSION"),
        crate::value(args, "--crate-type"),
        crate::value(args, "--target"),
        args.iter().any(|a| a == "--test"),
    ))
}

#[cfg(windows)]
pub fn report(mut lease: &TcpStream, sample: [u8; 16]) {
    let _ = lease.write_all(&sample);
}

pub fn acquire_cost(
    owner: u64,
    key: u64,
    heavy: bool,
    seed: bool,
    cost: u64,
) -> io::Result<TcpStream> {
    let mut profile = cost != 0 && key == 0 && !seed;
    setting("SKYFORGE_LINK_JOBS", 2, 256)?;
    limit()?;
    setting("SKYFORGE_IDLE_SECS", 10, 3600)?;
    let start = Instant::now();
    let mut launched = false;
    let mut delay = Duration::from_millis(12);
    loop {
        // Windows can spend the full connect timeout on a closed loopback
        // port, including during launch. Retry short probes within the same
        // three-second startup budget. Queued jobs still wait indefinitely.
        match connect(if cfg!(windows) { 20 } else { 250 }) {
            Ok(mut s) => match request(
                &mut s,
                match (heavy, seed) {
                    (true, _) if profile => b'l',
                    (false, _) if profile => b'j',
                    (true, true) => b'B',
                    (false, true) => b'C',
                    (true, false) => b'L',
                    _ => b'J',
                },
                owner,
                if profile { cost } else { key },
            )
            .and_then(|()| wait_for_grant(&mut s))
            {
                Ok(()) => return Ok(s),
                Err(e)
                    if matches!(
                        e.kind(),
                        io::ErrorKind::UnexpectedEof
                            | io::ErrorKind::ConnectionReset
                            | io::ErrorKind::BrokenPipe
                            | io::ErrorKind::ConnectionAborted
                    ) && start.elapsed() < HANDSHAKE =>
                {
                    // Older brokers close an unrecognized operation.
                    profile = false;
                }
                Err(e) => return Err(e),
            },
            Err(e)
                if matches!(
                    e.kind(),
                    io::ErrorKind::ConnectionRefused | io::ErrorKind::TimedOut
                ) && start.elapsed() < HANDSHAKE =>
            {
                if !launched {
                    launch()?;
                    launched = true;
                }
            }
            Err(e) => return Err(e),
        }
        thread::sleep(delay);
        delay = (delay * 2).min(Duration::from_millis(120));
    }
}

#[derive(Clone, Copy)]
struct Job {
    profile: u64,
    id: u64,
    owner: u64,
    key: u64,
    heavy: bool,
    seed: bool,
    phase: bool,
}
struct Pending {
    job: Job,
    socket: TcpStream,
}
enum Event {
    New(Pending),
    Done(u64, Option<[u8; 16]>),
    Status(TcpStream),
}

fn receive(mut s: TcpStream, id: u64, tx: Sender<Event>) -> io::Result<()> {
    s.set_nodelay(true)?;
    s.set_read_timeout(Some(HANDSHAKE))?;
    s.set_write_timeout(Some(HANDSHAKE))?;
    let mut buf = [0; 21];
    s.read_exact(&mut buf)?;
    if &buf[..4] != MAGIC {
        return Ok(());
    }
    s.write_all(MAGIC)?;
    if buf[4] == b'S' {
        let _ = tx.send(Event::Status(s));
        return Ok(());
    }
    let profile = matches!(buf[4], b'j' | b'l');
    if !profile && !matches!(buf[4], b'J' | b'L' | b'B' | b'C' | b'P' | b'F') {
        return Ok(());
    }
    let key = u64::from_be_bytes(buf[13..].try_into().unwrap());
    let job = Job {
        id,
        heavy: matches!(buf[4], b'L' | b'l' | b'B' | b'P' | b'F'),
        phase: matches!(buf[4], b'P' | b'F'),
        seed: matches!(buf[4], b'C' | b'B' | b'F'),
        owner: u64::from_be_bytes(buf[5..13].try_into().unwrap()),
        key: if profile { 0 } else { key },
        profile: if profile { key } else { 0 },
    };
    s.write_all(&[WAIT])?;
    s.set_read_timeout(None)?;
    if tx
        .send(Event::New(Pending {
            job,
            socket: s.try_clone()?,
        }))
        .is_ok()
    {
        let sample = if profile {
            let mut sample = [0; 16];
            s.read_exact(&mut sample).ok().map(|_| sample)
        } else {
            let _ = s.read(&mut [0]);
            None
        };
        let _ = tx.send(Event::Done(id, sample));
    }
    Ok(())
}

// Phase requests come from a compiler already holding a job slot. Requiring
// another slot here deadlocks when every running compiler is ready to link.
fn active(running: &[Job]) -> usize {
    running.iter().filter(|j| !j.phase).count()
}

// An F request is a regular link request plus a hint that rustc has
// finalized the seed. It must never queue behind its own compiler. Only
// the cold exclusion ends here. Both CPU and link budgets still apply.
fn phase_ready(phase: &mut Job, running: &mut [Job]) -> Option<u64> {
    if !phase.phase || !phase.seed {
        return None;
    }
    phase.seed = false;
    let key = std::mem::take(&mut phase.key);
    let producer = running.iter_mut().find(|job| {
        key != 0 && job.seed && !job.phase && job.key == key && job.owner == phase.owner
    })?;
    producer.key = 0;
    producer.seed = false;
    Some(key)
}

fn release_followers(queued: &mut [Pending], key: u64) {
    for p in queued {
        if p.job.seed && p.job.key == key {
            p.job.key = 0;
            p.job.seed = false;
        }
    }
}

// Drain ready link phases first, freeing their compiler slots and memory.
// Prefer the build with the fewest running jobs. FIFO breaks ties.
// A key is only a scheduling hint. Never copy or trust outputs on a match.
fn choose(
    running: &[Job],
    jobs: usize,
    links: usize,
    queued: impl Iterator<Item = Job>,
) -> Option<usize> {
    let slots_full = active(running) >= jobs;
    let full = running.iter().filter(|a| a.heavy).count() >= links;
    if slots_full && full {
        return None;
    }
    queued
        .enumerate()
        .filter(|(_, j)| !slots_full || j.phase)
        .filter(|(_, j)| !j.heavy || !full)
        .filter(|(_, j)| j.key == 0 || !running.iter().any(|a| a.key == j.key))
        .min_by_key(|(_, j)| {
            (
                !j.phase,
                running.iter().filter(|a| a.owner == j.owner).count(),
            )
        })
        .map(|(i, _)| i)
}

pub fn serve() -> io::Result<()> {
    let jobs = limit()?;
    let mut default_links = 2;
    if cfg!(all(windows, target_env = "msvc", target_arch = "x86_64")) {
        let cores = thread::available_parallelism().map_or(1, usize::from);
        if env::var_os("SKYFORGE_SESSION_DRIVER").as_deref() == Some("1".as_ref()) {
            default_links = session_links(cores);
        } else {
            #[cfg(windows)]
            if let Some((_, _, _, available)) = crate::resources::system() {
                default_links = wrapper_links(cores, available);
            }
        }
    }
    let links = setting("SKYFORGE_LINK_JOBS", default_links, 256)?.min(jobs);
    let idle = Duration::from_secs(setting("SKYFORGE_IDLE_SECS", 10, 3600)? as u64);
    let listener = match TcpListener::bind(address()?) {
        Ok(l) => l,
        Err(e) if e.kind() == io::ErrorKind::AddrInUse => return Ok(()),
        Err(e) => return Err(e),
    };
    let (tx, rx) = mpsc::channel();
    thread::spawn(move || {
        for (id, s) in listener.incoming().flatten().enumerate() {
            // Bound threads even if clients abandon the initial handshake.
            static CLIENTS: AtomicUsize = AtomicUsize::new(0);
            if CLIENTS.load(Ordering::Relaxed) >= MAX_CLIENTS {
                DROPPED.fetch_add(1, Ordering::Relaxed);
                continue;
            }
            CLIENTS.fetch_add(1, Ordering::Relaxed);
            let tx = tx.clone();
            if thread::Builder::new()
                .stack_size(128 * 1024)
                .spawn(move || {
                    let _ = receive(s, id as u64, tx);
                    CLIENTS.fetch_sub(1, Ordering::Relaxed);
                })
                .is_err()
            {
                DROPPED.fetch_add(1, Ordering::Relaxed);
                CLIENTS.fetch_sub(1, Ordering::Relaxed);
            }
        }
    });
    let mut budget = crate::pressure::Budget::new(
        jobs,
        links,
        env::var_os("SKYFORGE_ADAPTIVE").as_deref() == Some("1".as_ref()),
    );
    let mut running: Vec<Job> = vec![];
    if cfg!(windows) && env::var_os("SKYFORGE_COSTS").as_deref() == Some("1".as_ref()) {
        budget.enable_costs();
    }
    let mut queued: Vec<Pending> = vec![];
    let mut last = Instant::now();
    let (mut grants, mut waits, mut peak) = (0u64, 0u64, 0);
    loop {
        let timeout = if running.is_empty() {
            idle.saturating_sub(last.elapsed())
        } else {
            budget.timeout(idle)
        };
        let event = rx.recv_timeout(timeout);
        if !running.is_empty() || matches!(&event, Ok(Event::New(_))) {
            budget.refresh();
        }
        let status = matches!(&event, Ok(Event::Status(_)));
        match event {
            Err(RecvTimeoutError::Disconnected) => return Ok(()),
            Err(RecvTimeoutError::Timeout) if running.is_empty() => return Ok(()),
            // A recovered budget can admit waiters without a lease release.
            Err(RecvTimeoutError::Timeout) => {}
            Ok(Event::Status(mut s)) => {
                let _ = write!(
                    s, "skyforge pid={} jobs={jobs} link_jobs={links} active={} queued={} peak={peak} grants={grants} waits={waits} idle_secs={} dropped_clients={}{}",
                    process::id(), active(&running), queued.len(), idle.as_secs(), DROPPED.load(Ordering::Relaxed), budget.status()
                );
                if running.is_empty() && last.elapsed() >= idle {
                    return Ok(());
                }
                if queued.is_empty() {
                    continue;
                }
            }
            Ok(Event::New(mut p)) => {
                if queued.len() + running.len() >= MAX_CLIENTS {
                    DROPPED.fetch_add(1, Ordering::Relaxed);
                    let _ = p.socket.shutdown(std::net::Shutdown::Both);
                    continue;
                }
                if let Some(key) = phase_ready(&mut p.job, &mut running) {
                    release_followers(&mut queued, key);
                }
                if (!p.job.phase && active(&running) >= budget.jobs)
                    || (p.job.heavy && running.iter().filter(|a| a.heavy).count() >= budget.links)
                    || (p.job.key != 0 && running.iter().any(|j| j.key == p.job.key))
                {
                    waits += 1;
                }
                queued.push(p);
            }
            Ok(Event::Done(id, sample)) => {
                if let Some(raw) = sample {
                    if let Some(job) = running.iter().find(|j| j.id == id) {
                        budget.record(job.profile, raw);
                    }
                }
                // Only one cold producer is needed. Once it exits, all queued
                // followers can read rustc's latest committed session together.
                // A failed producer just leaves followers to compile cold.
                if let Some(seed) = running.iter().find(|a| a.id == id && a.seed) {
                    release_followers(&mut queued, seed.key);
                }
                running.retain(|a| a.id != id);
                queued.retain(|p| p.job.id != id);
            }
        }
        if !status {
            last = Instant::now();
        }
        while let Some(i) = choose(
            &running,
            budget.slots(running.iter().map(|j| j.profile)),
            budget.links,
            queued.iter().map(|p| p.job),
        ) {
            let mut p = queued.remove(i);
            if p.socket.write_all(&[GRANT]).is_ok() {
                running.push(p.job);
                grants += 1;
                peak = cmp::max(peak, active(&running));
            }
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    fn job(owner: u64, key: u64) -> Job {
        Job {
            profile: 0,
            id: 0,
            owner,
            key,
            heavy: false,
            seed: false,
            phase: false,
        }
    }
    #[test]
    fn a_finalized_seed_releases_only_its_own_followers_without_freeing_capacity() {
        let mut running = [
            Job {
                seed: true,
                ..job(1, 42)
            },
            Job {
                seed: true,
                ..job(2, 43)
            },
        ];
        let publish = |owner| Job {
            phase: true,
            heavy: true,
            seed: true,
            ..job(owner, 42)
        };
        let mut wrong = publish(2);
        assert_eq!(phase_ready(&mut wrong, &mut running), None);
        assert_eq!(wrong.key, 0);
        assert_eq!(running[0].key, 42);
        let mut phase = publish(1);
        assert_eq!(phase_ready(&mut phase, &mut running), Some(42));
        assert_eq!(phase.key, 0);
        assert_eq!(active(&running), 2);
        assert_eq!(running[1].key, 43);
        assert_eq!(choose(&running, 2, 1, [phase].into_iter()), Some(0));
        assert_eq!(choose(&running, 2, 1, [job(3, 42)].into_iter()), None);
        assert_eq!(
            choose(&running, 3, 1, [job(3, 43), job(4, 42)].into_iter()),
            Some(1)
        );
    }

    #[test]
    fn prepared_link_budget_is_bounded() {
        assert_eq!(wrapper_links(24, 15 << 30), 2);
        assert_eq!(wrapper_links(8, 20 << 30), 2);
        assert_eq!(wrapper_links(16, 16 << 30), 3);
        assert_eq!(
            [1, 8, 12, 16, 24, 128].map(session_links),
            [2, 2, 3, 4, 5, 5]
        );
    }
    #[test]
    fn prefers_less_busy_build() {
        assert_eq!(
            choose(
                &[job(1, 0)],
                4,
                2,
                [job(1, 0), job(2, 0), job(3, 0)].into_iter()
            ),
            Some(1)
        );
    }
    #[test]
    fn heavy_work_does_not_block_lighter_jobs() {
        let link = Job {
            heavy: true,
            ..job(1, 0)
        };
        assert_eq!(
            choose(&[link], 4, 1, [link, job(2, 0)].into_iter()),
            Some(1)
        );
        assert_eq!(choose(&[link], 4, 2, [link].into_iter()), Some(0));
    }
    #[test]
    fn linking_uses_the_existing_compiler_slot_and_shared_link_limit() {
        let compiler = job(1, 0);
        let phase = Job {
            phase: true,
            heavy: true,
            ..compiler
        };
        let old_link = Job {
            heavy: true,
            ..job(2, 0)
        };
        assert_eq!(
            choose(&[compiler], 1, 1, [old_link, phase].into_iter()),
            Some(1)
        );
        assert_eq!(
            choose(&[compiler, old_link], 2, 1, [phase].into_iter()),
            None
        );
        assert_eq!(
            choose(&[compiler, phase], 2, 1, [old_link].into_iter()),
            None
        );
        assert_eq!(
            choose(&[compiler, phase], 2, 1, [job(3, 0)].into_iter()),
            Some(0)
        );
    }
    #[test]
    fn skips_blocked_keys() {
        assert_eq!(
            choose(&[job(1, 42)], 4, 2, [job(2, 42), job(3, 0)].into_iter()),
            Some(1)
        );
        assert_eq!(choose(&[job(1, 42)], 4, 2, [job(2, 42)].into_iter()), None);
    }

    #[test]
    fn large_queue_preserves_key_exclusion_and_owner_fifo() {
        let running: Vec<_> = (1..=32).map(|i| job(i, i)).collect();
        let mut pending = vec![job(1, 0); 256];
        pending[1] = job(100, 32);
        pending[55] = job(101, 0);
        pending[56] = job(102, 0);
        assert_eq!(choose(&running, 33, 2, pending.iter().copied()), Some(55));
        pending[99].phase = true;
        pending[99].heavy = true;
        assert_eq!(choose(&running, 33, 2, pending.iter().copied()), Some(99));
    }

    #[test]
    fn no_scan_when_both_budgets_exhausted() {
        let heavy = Job {
            heavy: true,
            ..job(1, 0)
        };
        let queued = std::iter::from_fn(|| panic!("unnecessary queue scan"));
        assert_eq!(choose(&[heavy], 1, 1, queued), None);
    }
}
