//! Prepared test sessions. Only the original process creates the
//! Cargo command. Later requests can ask for another cycle, never supply
//! arguments, environment, source data or executable paths to that command.
mod budget;
mod heartbeat;
mod shutdown;
mod terminal;
mod watch;
use crate::{fingerprint, runtime, variable};
pub use shutdown::shutdown;
use std::{
    env,
    ffi::{OsStr, OsString},
    fs::{self, File},
    io::{self, Write},
    path::{Path, PathBuf},
    process::{self, Command, ExitCode, Stdio},
    time::{Duration, Instant, SystemTime},
};
pub use watch::Watch as SessionWatch;
use watch::Watch;

fn enabled(args: &[OsString]) -> bool {
    let shared = args.first().is_some_and(|a| a == "share");
    let flags = if shared { &args[1..] } else { args };
    flags.first().is_some_and(|a| a == "test")
        && crate::session_args(flags, true)
        && !runtime::bundled()
        && (!(shared || crate::share::enabled())
            || (variable("SKYFORGE_NATIVE_SCHEDULE").is_none_or(|v| v == "1")
                && [
                    "SKYFORGE_FRONTEND",
                    "SKYFORGE_FRONTEND_DIR",
                    "SKYFORGE_SEMANTIC_DIR",
                    "SKYFORGE_BORROW_METADATA",
                    "SKYFORGE_DIRECT_SEED",
                    "SKYFORGE_IN_COMPILER",
                ]
                .iter()
                .all(|key| variable(key).is_none())))
        && variable("SKYFORGE_SYSTEM").is_none()
        && variable("SKYFORGE_SESSION_DRIVER").is_none()
        && variable("CARGO_MAKEFLAGS").is_none()
        && variable("MAKEFLAGS").is_none()
        && variable("MFLAGS").is_none()
        && variable("SKYFORGE_REPEAT").is_none()
        && variable("SKYFORGE_INTERNAL_ONCE").is_none()
        && variable("SKYFORGE_INTERNAL_READY").is_none()
        && variable("SKYFORGE_PERSIST").is_none_or(|v| v == "1")
}

fn plain_dir(metadata: &fs::Metadata) -> bool {
    #[cfg(windows)]
    {
        use std::os::windows::fs::MetadataExt;
        // Also reject junctions, which may not present as symlinks.
        if metadata.file_attributes() & 0x400 != 0 {
            return false;
        }
    }
    metadata.is_dir() && !metadata.is_symlink()
}

fn root() -> io::Result<PathBuf> {
    let home = variable(if cfg!(windows) {
        "LOCALAPPDATA"
    } else {
        "HOME"
    })
    .map(PathBuf::from)
    .filter(|p| p.is_absolute())
    .ok_or_else(|| io::Error::other("missing user home for persistent sessions"))?;
    let dir = home.join(".skyforge").join("sessions-v2");
    let mut builder = fs::DirBuilder::new();
    #[cfg(unix)]
    {
        use std::os::unix::fs::DirBuilderExt;
        builder.mode(0o700);
    }
    builder.recursive(true).create(&dir)?;
    // Only the owner may read a foreground ticket or plant a session.
    let metadata = fs::symlink_metadata(&dir)?;
    if !plain_dir(&metadata) {
        return Err(io::Error::other("invalid private session directory"));
    }
    #[cfg(unix)]
    {
        use std::os::unix::fs::MetadataExt;
        #[allow(unsafe_code)]
        fn user() -> u32 {
            unsafe extern "C" {
                fn geteuid() -> u32;
            }
            // SAFETY: geteuid has no preconditions and returns uid_t.
            unsafe { geteuid() }
        }
        if metadata.uid() != user() || metadata.mode() & 0o077 != 0 {
            return Err(io::Error::other("session directory is not private"));
        }
    }
    Ok(dir)
}

// No environment values or credentials are written to the rendezvous file.
fn key(args: &[OsString], cmd: &Command) -> io::Result<String> {
    let mut vars: Vec<_> = env::vars_os().collect();
    vars.sort();
    let exe = env::current_exe()?;
    let fork = Path::new(cmd.get_program());
    let driver = fork.with_file_name(format!("skyforge-rustc{}", env::consts::EXE_SUFFIX));
    let time = |p: &Path| p.metadata()?.modified();
    let identity = (
        args,
        vars,
        env::current_dir()?,
        &exe,
        time(&exe)?,
        fork,
        time(fork)?,
        time(&driver)?,
        cmd.get_envs()
            .filter(|(k, _)| *k != "SKYFORGE_BUILD")
            .collect::<Vec<_>>(),
    );
    Ok(format!("{:016x}", fingerprint(identity)))
}

#[cfg(windows)]
use crate::broker::windows::Host;
#[cfg(not(windows))]
use process::Child as Host;

// Only fall back before dispatch. An ambiguous response after sending the
// request is an error, never permission to run a build script twice.
pub fn try_run<T>(
    args: &[OsString],
    reserve: fn(&mut Command) -> T,
) -> Option<io::Result<ExitCode>> {
    if !enabled(args) || !runtime::prepared() {
        return None;
    }
    let explicit = variable("SKYFORGE_PERSIST").is_some();
    if !explicit
        && ([
            "RUSTC",
            "RUSTDOC",
            "RUSTC_WORKSPACE_WRAPPER",
            "CARGO_BUILD_RUSTC",
            "CARGO_BUILD_RUSTC_WORKSPACE_WRAPPER",
            "SKYFORGE_INNER_WRAPPER",
            "CARGO_BUILD_TARGET",
            "RUSTFLAGS",
            "CARGO_ENCODED_RUSTFLAGS",
            "RUSTC_BOOTSTRAP",
        ]
        .iter()
        .any(|key| variable(key).is_some())
            || !crate::config::automatic_session())
    {
        return None;
    }
    let cmd = match runtime::persistent_session(args, true) {
        Ok(cmd) => cmd,
        Err(error) if explicit => return Some(Err(error)),
        Err(_) => return None,
    };
    let root = root().ok()?;
    Some(run(args, cmd, root, reserve))
}

fn run<T>(
    args: &[OsString],
    cmd: Command,
    root: PathBuf,
    reserve: fn(&mut Command) -> T,
) -> io::Result<ExitCode> {
    let prefix = format!("{}-", key(args, &cmd)?);
    // An atomic rename claims exactly one idle process. Concurrent callers
    // use a fresh foreground invocation instead of racing the same pipe.
    let mut busy = false;
    'hosts: for entry in fs::read_dir(&root)?.flatten() {
        if !entry
            .file_name()
            .as_encoded_bytes()
            .starts_with(prefix.as_bytes())
            || !entry.file_type().is_ok_and(|kind| kind.is_dir())
        {
            continue;
        }
        let dir = entry.path();
        let alive = dir.join("alive");
        if !heartbeat::recent(&alive) {
            continue;
        }
        // The last client can start a new process before the host has
        // consumed its acknowledgement. Register before checking the file
        // so that a fast response cannot be missed.
        let mut changes = Watch::new(&dir);
        let idle = dir.join("idle");
        let request = dir.join("request");
        for attempt in 0..3 {
            if attempt > 0 {
                changes.wait(Duration::from_millis(8));
            }
            if fs::rename(&idle, &request).is_err() {
                continue;
            }
            if variable("SKYFORGE_TRACE").is_some() {
                eprintln!("skyforge: resumed prepared session");
            }
            let answer = receive(&dir, None, changes, !args.iter().any(|a| a == "--no-run"));
            // The host can die between our liveness check and the rename.
            // Only the process that removes this ticket may dispatch. A
            // missing ticket means Cargo may already have run the command.
            if answer.is_err() && fs::remove_file(&request).is_ok() {
                continue 'hosts;
            }
            return answer;
        }
        if heartbeat::recent(&alive) {
            busy = true;
        }
    }
    // Only a new session needs to observe unrelated hosts.
    let (live, limit) = budget::admission(&root)?;
    if busy || live >= limit {
        // This command owns the caller's console and can run tests directly.
        if variable("SKYFORGE_TRACE").is_some() {
            eprintln!(
                "skyforge: prepared session running once busy={busy} live={live} limit={limit}"
            );
        }
        let mut cmd = runtime::persistent_session(args, false)?;
        cmd.env("SKYFORGE_INTERNAL_ONCE", "1");
        let _owner = reserve(&mut cmd);
        return Ok(crate::exit(cmd.status()?));
    }
    let nonce = format!("{:016x}", fingerprint((process::id(), SystemTime::now())));
    #[cfg(windows)]
    let child = crate::broker::windows::host(&nonce, args)?;
    #[cfg(not(windows))]
    let child = {
        let mut host = Command::new(env::current_exe()?);
        host.arg("--skyforge-host")
            .arg(&nonce)
            .args(args)
            .stdin(Stdio::null())
            .stdout(Stdio::null())
            .stderr(Stdio::null());
        #[cfg(unix)]
        {
            use std::os::unix::process::CommandExt;
            host.process_group(0);
        }
        host.spawn()?
    };
    let dir = root.join(format!("{prefix}{nonce}"));
    receive(
        &dir,
        Some(child),
        Watch::new(&dir),
        !args.iter().any(|a| a == "--no-run"),
    )
}

fn receive(
    dir: &Path,
    mut child: Option<Host>,
    mut changes: Watch,
    mut foreground: bool,
) -> io::Result<ExitCode> {
    let mut alive = Instant::now();
    // An existing host already published its marker. Check once after a
    // stalled handoff, then at most once per heartbeat for longer builds.
    // A newly spawned host still gets the full startup grace period.
    let mut check_after = if child.is_none() {
        Duration::from_millis(200)
    } else {
        heartbeat::STALE
    };
    let mut output = terminal::Output::default();
    loop {
        if let Ok(status) = fs::read_to_string(dir.join("result")) {
            let code = status.parse::<u8>().map_err(io::Error::other)?;
            output.drain(dir)?;
            drop(output);
            fs::remove_file(dir.join("result"))?;
            return Ok(ExitCode::from(code));
        }
        if foreground && dir.join("terminal").is_file() {
            terminal::run(dir, &mut output)?;
            foreground = false;
            alive = Instant::now();
            continue;
        }
        if let Some(child) = child.as_mut() {
            if child.try_wait()?.is_some() {
                return Err(io::Error::other(
                    "session host exited before reporting completion",
                ));
            }
        }
        if alive.elapsed() >= check_after {
            if !heartbeat::recent(&dir.join("alive")) {
                return Err(io::Error::other("lost session host"));
            }
            alive = Instant::now();
            check_after = Duration::from_secs(1);
        }
        changes.wait(Duration::from_millis(100));
    }
}

pub fn host<T>(
    nonce: &OsStr,
    args: &[OsString],
    reserve: impl FnOnce(&mut Command) -> T,
) -> io::Result<ExitCode> {
    let nonce = nonce
        .to_str()
        .ok_or_else(|| io::Error::other("invalid nonce"))?;
    if nonce.len() != 16 || !nonce.bytes().all(|b| b.is_ascii_hexdigit()) || !enabled(args) {
        return Err(io::Error::other("invalid host"));
    }
    let mut cmd = runtime::persistent_session(args, true)?;
    let dir = root()?.join(format!("{}-{nonce}", key(args, &cmd)?));
    if variable("SKYFORGE_GRAPH_WRITES").as_deref() == Some(OsStr::new("checkpoint")) {
        // A counter is meaningful inside this host only. Generate its tag
        // after computing the rendezvous key shared by all clients.
        cmd.env("SKYFORGE_CHECKPOINT_SESSION", nonce);
    }
    // Session-private resources must live until Cargo and its workers
    // exit. Their identities cannot participate in client rendezvous.
    let owner = reserve(&mut cmd);
    fs::create_dir(&dir)?;
    let result = serve(&dir, &mut cmd, owner);
    let _ = fs::remove_dir_all(&dir);
    result.map(|()| ExitCode::SUCCESS)
}

fn serve<T>(dir: &Path, cmd: &mut Command, owner: T) -> io::Result<()> {
    let mut changes = Watch::new(dir);
    let workers = budget::workers();
    let alive = heartbeat::create(&dir.join("alive"), workers)?;
    let mut owner = Some(owner);
    let mut tick = Instant::now();
    let mut pause = |timeout| -> io::Result<()> {
        if tick.elapsed() >= Duration::from_secs(1) {
            alive.set_modified(SystemTime::now())?;
            tick = Instant::now();
        }
        changes.wait(timeout);
        Ok(())
    };
    let out = File::options()
        .create_new(true)
        .append(true)
        .open(dir.join("out"))?;
    let err = File::options()
        .create_new(true)
        .append(true)
        .open(dir.join("err"))?;
    let complete = dir.join("complete");
    let result = dir.join("result");
    let request = dir.join("request");
    let idle = dir.join("idle");
    let shutdown = dir.join("shutdown");
    let mut cargo = cmd
        .env("SKYFORGE_INTERNAL_READY", dir)
        .env("SKYFORGE_SESSION_IDLE", "15")
        .stdin(Stdio::piped())
        .stdout(out.try_clone()?)
        .stderr(err.try_clone()?)
        .spawn()?;
    const CYCLES: usize = 32;
    let mut budget = budget::Idle::new(workers);
    for cycle in 1..=CYCLES {
        let status = loop {
            if complete.is_file() {
                fs::remove_file(&complete)?;
                break 0;
            }
            if let Some(status) = cargo.try_wait()? {
                // Exiting without the independent completion marker cannot
                // certify a successful build, even for an older Cargo fork.
                break status.code().filter(|n| (1..=255).contains(n)).unwrap_or(1);
            }
            pause(Duration::from_millis(64))?;
        };
        let retiring = status != 0 || cycle == CYCLES || !budget.keep(dir);
        if retiring {
            // Release worker seals and the private object directory before
            // the terminal reply. An immediate successor can then acquire
            // its own receipt without colliding with its predecessor.
            drop(cargo.stdin.take());
            cargo.wait()?;
            drop(owner.take());
        }
        fs::write(dir.join("pending"), status.to_string())?;
        fs::rename(dir.join("pending"), &result)?;
        let start = Instant::now();
        while result.exists() && start.elapsed() < Duration::from_secs(10) {
            pause(Duration::from_millis(500))?;
        }
        if retiring {
            return Ok(());
        }
        if result.exists() {
            break;
        }
        // Windows append-only handles do not have truncate permission.
        for name in ["out", "err"] {
            File::options()
                .write(true)
                .truncate(true)
                .open(dir.join(name))?;
        }
        File::create_new(&idle)?;
        while !request.exists() {
            // Only this host may retire a ticket. If a client claimed it
            // first, process its command before considering shutdown again.
            if start.elapsed() >= Duration::from_secs(10) || !budget.keep(dir) || shutdown.is_file()
            {
                if let Err(error) = fs::remove_file(&idle) {
                    if request.exists() {
                        break;
                    }
                    return Err(error);
                }
                drop(cargo.stdin.take());
                cargo.wait()?;
                return Ok(());
            }
            pause(Duration::from_millis(500))?;
        }
        fs::remove_file(&request)?;
        cargo.stdin.as_mut().unwrap().write_all(b"\n")?;
    }
    drop(cargo.stdin.take());
    cargo.wait()?;
    Ok(())
}
