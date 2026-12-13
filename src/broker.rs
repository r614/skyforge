//! Local admission control. No command line, source, or compiler output crosses the socket.
use std::{
    cmp, env,
    io::{self, Read, Write},
    net::{Ipv4Addr, SocketAddrV4, TcpListener, TcpStream},
    process::{self, Command, Stdio},
    sync::{
        atomic::{AtomicUsize, Ordering},
        mpsc::{self, RecvTimeoutError, Sender},
    },
    thread,
    time::{Duration, Instant},
};

const MAGIC: &[u8; 4] = b"SKF1";
const WAIT: u8 = 1;
const GRANT: u8 = 2;
const MAX_CLIENTS: usize = 1024;
const HANDSHAKE: Duration = Duration::from_secs(3);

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

fn connect() -> io::Result<TcpStream> {
    let s = TcpStream::connect_timeout(&address()?.into(), Duration::from_millis(250))?;
    s.set_nodelay(true)?;
    s.set_read_timeout(Some(HANDSHAKE))?;
    s.set_write_timeout(Some(HANDSHAKE))?;
    Ok(s)
}

// Windows can pass existing inheritable handles to a child even when the
// child's standard streams are redirected. A copy of Cargo's output pipe
// would keep Cargo waiting for EOF until the broker's idle timeout.
#[cfg(windows)]
#[allow(unsafe_code)]
fn isolate_cargo_pipes() {
    use std::os::windows::io::{AsRawHandle, RawHandle};
    #[link(name = "kernel32")]
    unsafe extern "system" {
        fn SetHandleInformation(handle: RawHandle, mask: u32, flags: u32) -> i32;
    }
    const HANDLE_FLAG_INHERIT: u32 = 1;
    for handle in [
        io::stdin().as_raw_handle(),
        io::stdout().as_raw_handle(),
        io::stderr().as_raw_handle(),
    ] {
        // SAFETY: these are borrowed process standard handles. The call changes
        // only their inherit flag, never closes them, and tolerates missing streams.
        unsafe {
            SetHandleInformation(handle, HANDLE_FLAG_INHERIT, 0);
        }
    }
}

fn launch() -> io::Result<()> {
    let mut command = Command::new(env::current_exe()?);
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
    #[cfg(windows)]
    {
        use std::os::windows::process::CommandExt;
        isolate_cargo_pipes();
        // Cargo may clean up its Windows job when it exits. The coordinator
        // serves other builds too, so request an independent lifetime.
        const CREATE_NO_WINDOW: u32 = 0x08000000;
        const CREATE_BREAKAWAY_FROM_JOB: u32 = 0x01000000;
        command.creation_flags(CREATE_NO_WINDOW | CREATE_BREAKAWAY_FROM_JOB);
        if let Some(path) = env::var_os("SystemRoot") {
            command.current_dir(path);
        }
    }
    #[cfg(windows)]
    let mut child = {
        use std::os::windows::process::CommandExt;
        match command.spawn() {
            Err(e) if e.kind() == io::ErrorKind::PermissionDenied => {
                command.creation_flags(0x08000000).spawn()?
            }
            child => child?,
        }
    };
    #[cfg(not(windows))]
    let mut child = command.spawn()?;
    thread::spawn(move || {
        let _ = child.wait();
    });
    Ok(())
}

fn request(s: &mut TcpStream, op: u8, owner: u64, key: u64) -> io::Result<()> {
    let mut buf = [0u8; 21];
    buf[..4].copy_from_slice(MAGIC);
    buf[4] = op;
    buf[5..13].copy_from_slice(&owner.to_be_bytes());
    buf[13..].copy_from_slice(&key.to_be_bytes());
    s.write_all(&buf)?;
    let mut ack = [0; 4];
    s.read_exact(&mut ack)?;
    if &ack != MAGIC {
        return Err(io::Error::other("unexpected service on SKYFORGE_PORT"));
    }
    Ok(())
}

pub fn status() -> io::Result<()> {
    let mut s = match connect() {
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
pub fn acquire(owner: u64, key: u64, heavy: bool) -> io::Result<TcpStream> {
    setting("SKYFORGE_LINK_JOBS", 2, 256)?;
    limit()?;
    setting("SKYFORGE_IDLE_SECS", 10, 3600)?;
    let start = Instant::now();
    let mut launched = false;
    loop {
        match connect() {
            Ok(mut s) => match request(&mut s, if heavy { b'L' } else { b'J' }, owner, key) {
                Ok(()) => {
                    let mut byte = [0];
                    s.read_exact(&mut byte)?;
                    if byte[0] == WAIT {
                        s.set_read_timeout(None)?;
                        s.read_exact(&mut byte)?;
                        if byte[0] == GRANT {
                            return Ok(s);
                        }
                    }
                    return Err(io::Error::other("scheduler rejected job"));
                }
                Err(e)
                    if matches!(
                        e.kind(),
                        io::ErrorKind::UnexpectedEof | io::ErrorKind::ConnectionReset
                    ) && start.elapsed() < HANDSHAKE => {}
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
        thread::sleep(Duration::from_millis(12));
    }
}

#[derive(Clone, Copy)]
struct Job {
    id: u64,
    owner: u64,
    key: u64,
    heavy: bool,
}
struct Pending {
    job: Job,
    socket: TcpStream,
}
enum Event {
    New(Pending),
    Done(u64),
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
    if !matches!(buf[4], b'J' | b'L') {
        return Ok(());
    }
    let job = Job {
        id,
        heavy: buf[4] == b'L',
        owner: u64::from_be_bytes(buf[5..13].try_into().unwrap()),
        key: u64::from_be_bytes(buf[13..].try_into().unwrap()),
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
        let _ = s.read(&mut [0]);
        let _ = tx.send(Event::Done(id));
    }
    Ok(())
}

// Prefer the build with the fewest running jobs. FIFO breaks ties.
// A key is only a scheduling hint. Never copy or trust outputs on a match.
fn choose(running: &[Job], links: usize, queued: impl Iterator<Item = Job>) -> Option<usize> {
    let full = running.iter().filter(|a| a.heavy).count() >= links;
    queued
        .enumerate()
        .filter(|(_, j)| !j.heavy || !full)
        .filter(|(_, j)| j.key == 0 || !running.iter().any(|a| a.key == j.key))
        .min_by_key(|(_, j)| running.iter().filter(|a| a.owner == j.owner).count())
        .map(|(i, _)| i)
}

pub fn serve() -> io::Result<()> {
    let jobs = limit()?;
    let links = setting("SKYFORGE_LINK_JOBS", 2, 256)?.min(jobs);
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
                CLIENTS.fetch_sub(1, Ordering::Relaxed);
            }
        }
    });
    let mut running: Vec<Job> = vec![];
    let mut queued: Vec<Pending> = vec![];
    let mut last = Instant::now();
    let (mut grants, mut waits, mut peak) = (0u64, 0u64, 0);
    loop {
        let timeout = if running.is_empty() {
            idle.saturating_sub(last.elapsed())
        } else {
            idle
        };
        match rx.recv_timeout(timeout) {
            Err(RecvTimeoutError::Disconnected) => return Ok(()),
            Err(RecvTimeoutError::Timeout) if running.is_empty() => return Ok(()),
            Err(RecvTimeoutError::Timeout) => continue,
            Ok(Event::Status(mut s)) => {
                let _=write!(s,"skyforge pid={} jobs={jobs} link_jobs={links} active={} queued={} peak={peak} grants={grants} waits={waits} idle_secs={}",process::id(),running.len(),queued.len(),idle.as_secs());
                if running.is_empty() && last.elapsed() >= idle {
                    return Ok(());
                }
                continue;
            }
            Ok(Event::New(p)) => {
                if queued.len() + running.len() >= MAX_CLIENTS {
                    let _ = p.socket.shutdown(std::net::Shutdown::Both);
                    continue;
                }
                if running.len() >= jobs
                    || (p.job.heavy && running.iter().filter(|a| a.heavy).count() >= links)
                    || (p.job.key != 0 && running.iter().any(|j| j.key == p.job.key))
                {
                    waits += 1;
                }
                queued.push(p);
            }
            Ok(Event::Done(id)) => {
                running.retain(|a| a.id != id);
                queued.retain(|p| p.job.id != id);
            }
        }
        last = Instant::now();
        while running.len() < jobs {
            let Some(i) = choose(&running, links, queued.iter().map(|p| p.job)) else {
                break;
            };
            let mut p = queued.remove(i);
            if p.socket.write_all(&[GRANT]).is_ok() {
                running.push(p.job);
                grants += 1;
                peak = cmp::max(peak, running.len());
            }
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    fn job(owner: u64, key: u64) -> Job {
        Job {
            id: 0,
            owner,
            key,
            heavy: false,
        }
    }
    #[test]
    fn prefers_less_busy_build() {
        assert_eq!(
            choose(
                &[job(1, 0)],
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
        assert_eq!(choose(&[link], 1, [link, job(2, 0)].into_iter()), Some(1));
        assert_eq!(choose(&[link], 2, [link].into_iter()), Some(0));
    }
    #[test]
    fn skips_blocked_keys() {
        assert_eq!(
            choose(&[job(1, 42)], 2, [job(2, 42), job(3, 0)].into_iter()),
            Some(1)
        );
        assert_eq!(choose(&[job(1, 42)], 2, [job(2, 42)].into_iter()), None);
    }
}
