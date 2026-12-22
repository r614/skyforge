#![deny(unsafe_code)]
mod args;
#[doc(hidden)]
pub use args::cargo_file as inspect_cargo_args;
mod benchmark;
mod broker;
mod config;
mod explain;
mod persistent;
mod pressure;
#[cfg(target_os = "linux")]
#[doc(hidden)]
pub use pressure::worker_retention_limit;
mod protocol;
#[cfg(windows)]
mod resources;
mod runtime;
mod share;
#[cfg(any(windows, target_os = "linux"))]
#[doc(hidden)]
pub use share::{validate_pinned_frame, ColdBaseline, SessionHistory};
mod storage;
#[doc(hidden)]
pub use persistent::SessionWatch;
use std::{
    env,
    ffi::{OsStr, OsString},
    hash::{DefaultHasher, Hash, Hasher},
    io,
    path::Path,
    process::{self, Command, ExitCode, ExitStatus},
};
#[cfg(windows)]
#[doc(hidden)]
pub use storage::local_ntfs;

const HELP: &str = "cargo skyforge <cargo-command> [arguments...]
cargo skyforge status
cargo skyforge explain [share] <cargo-command> [arguments...]
cargo skyforge compiler install [prepared-directory]
cargo skyforge dev <build|test|run> [arguments...] (nightly Cranelift)
cargo skyforge share [--remap-dependencies] <cargo-command> [arguments...]
cargo skyforge session test --frozen [arguments...] (prepared stable installation)
cargo skyforge session shutdown (close this user's idle prepared sessions)
cargo skyforge session reset (require idle sessions and clear saved MSVC link records)
cargo skyforge stats
cargo skyforge benchmark [--help]

Examples:
  cargo skyforge share test --release
  cargo skyforge check --workspace

Set SKYFORGE_JOBS to cap active compiler wrappers across builds.
Set SKYFORGE_ADAPTIVE=1 to reduce concurrency under pressure on Windows or Linux.
Set SKYFORGE_REPEAT=1 to repeat compatible interactive frozen tests in a prepared session.
Prepared components retain compatible test sessions. Set SKYFORGE_PERSIST=0 to disable.
Set SKYFORGE_FRONTEND=1 to share rustc query checkpoints across prepared sessions.
The coordinator starts on demand and stops after 10 seconds idle.
For ordinary cargo commands set RUSTC_WRAPPER=cargo-skyforge.
Share uses Git worktrees or SKYFORGE_COPIES, incremental release builds, and remapped source paths.
--remap-dependencies extends path mapping to dependencies. Absolute file!() paths can change.";

fn exit(status: ExitStatus) -> ExitCode {
    #[cfg(unix)]
    {
        use std::os::unix::process::ExitStatusExt;
        if let Some(s) = status.signal() {
            return ExitCode::from((128 + s) as u8);
        }
    }
    ExitCode::from(status.code().unwrap_or(1) as u8)
}

fn variable(name: &str) -> Option<OsString> {
    env::var_os(name).filter(|s| !s.is_empty())
}

fn is_self(name: &OsStr) -> bool {
    let path = Path::new(name);
    path.file_stem() == Some(OsStr::new("cargo-skyforge"))
        || path
            .canonicalize()
            .is_ok_and(|p| env::current_exe().ok().as_ref() == Some(&p))
}

fn schedule(cargo: &mut Command) -> io::Result<bool> {
    let Ok(configured) = config::sccache() else {
        eprintln!("skyforge: cannot safely compose Cargo configuration, running Cargo without scheduling or sharing");
        return Ok(false);
    };
    if let Some(wrapper) = variable("RUSTC_WRAPPER")
        .or(configured)
        .filter(|w| !is_self(w))
    {
        cargo.env("SKYFORGE_INNER_WRAPPER", wrapper);
    }
    cargo.env("RUSTC_WRAPPER", runtime::wrapper()?);
    Ok(true)
}

fn subcommand<T>(args: &[OsString], reserve: fn(&mut Command) -> T) -> io::Result<ExitCode> {
    match args.first().and_then(|v| v.to_str()) {
        None | Some("help" | "-h" | "--help") => {
            if runtime::bundled() {
                println!("skyforge <cargo-command> [arguments...]\nskyforge enable opens a pinned shell. skyforge cargo runs without scheduling.\nRun skyforge version -v for the selected Cargo. SKYFORGE_SYSTEM=1 uses system Cargo.\n");
            } else {
                println!("skyforge <cargo-command> [arguments...]\nskyforge enable opens a scheduled shell using your existing toolchain.\n");
            }
            println!("{HELP}");
            return Ok(ExitCode::SUCCESS);
        }
        Some("-V" | "--version") => {
            println!("skyforge {}", env!("CARGO_PKG_VERSION"));
            return Ok(ExitCode::SUCCESS);
        }
        Some("enable") if args.len() == 1 => {
            let mut shell = runtime::shell()?;
            if !runtime::bundled() {
                schedule(&mut shell)?;
            }
            return Ok(exit(shell.status()?));
        }
        Some("cargo") => {
            return Ok(exit(runtime::cargo(&args[1..])?.args(&args[1..]).status()?));
        }
        Some("dev") => return development(&args[1..]),
        Some("session") if args.get(1).is_some_and(|v| v == "shutdown" || v == "reset") => {
            if args.len() != 2 {
                return Err(io::Error::other(
                    "use skyforge session shutdown or skyforge session reset",
                ));
            }
            persistent::shutdown(args[1] == "reset")?;
            return Ok(ExitCode::SUCCESS);
        }
        Some("session") if !runtime::bundled() => {
            return Ok(exit(runtime::session(&args[1..])?.status()?));
        }
        Some("benchmark") => {
            benchmark::run(&args[1..])?;
            return Ok(ExitCode::SUCCESS);
        }
        Some("compiler") => {
            if !(2..=3).contains(&args.len()) || args[1] != "install" {
                return Err(io::Error::other(
                    "use skyforge compiler install <trusted prepared directory>",
                ));
            }
            runtime::install(args.get(2).map(Path::new))?;
            return Ok(ExitCode::SUCCESS);
        }
        Some("stats") => {
            share::Repo::inspect()?.stats()?;
            return Ok(ExitCode::SUCCESS);
        }
        Some("status") => {
            broker::status()?;
            return Ok(ExitCode::SUCCESS);
        }
        _ => {}
    }
    if args[0] == "test" || args[0] == "share" {
        if let Some(result) = persistent::try_run(args, reserve) {
            return result;
        }
    }
    if args[0] == "test"
        && variable("SKYFORGE_REPEAT").as_deref() == Some(OsStr::new("1"))
        && !runtime::bundled()
        && !share::enabled()
        && variable("SKYFORGE_SYSTEM").is_none()
        && io::IsTerminal::is_terminal(&io::stdin())
        && io::IsTerminal::is_terminal(&io::stdout())
        && session_args(args, false)
    {
        match runtime::session(args) {
            Ok(mut command) => return Ok(exit(command.status()?)),
            Err(e) => eprintln!("skyforge: {e}; running once"),
        }
    }
    let report = args[0] == "explain";
    let args = if report { &args[1..] } else { args };
    if args.is_empty() {
        println!(
            "skyforge {} (configured ceiling {} jobs)",
            env!("CARGO_PKG_VERSION"),
            broker::limit()?
        );
        runtime::component_status()?;
        broker::status()?;
        println!("Use skyforge explain [share] test --no-run to measure a build.");
        return Ok(ExitCode::SUCCESS);
    }
    let explicit = args[0] == "share";
    let args = if explicit { &args[1..] } else { args };
    let map_deps = explicit && args.first().is_some_and(|a| a == "--remap-dependencies");
    let args = if map_deps { &args[1..] } else { args };
    let mut cargo = runtime::cargo(args)?;
    if !schedule(&mut cargo)? {
        return Ok(exit(cargo.args(args).status()?));
    }
    broker::limit()?;
    if explicit || share::enabled() {
        if !matches!(
            args.first().and_then(|v| v.to_str()),
            Some("build" | "b" | "test" | "t" | "bench" | "check" | "c" | "run" | "r" | "rustc")
        ) {
            return Err(io::Error::other(
                "use cargo skyforge share <build|test|check|run|bench|rustc> [arguments]",
            ));
        }
        share::Repo::discover()?.configure(&mut cargo, args, map_deps)?;
    }
    cargo
        .env("SKYFORGE_BUILD", process::id().to_string())
        .args(args);
    if report {
        return Ok(exit(explain::Report::start(&mut cargo)?.run(&mut cargo)?));
    }
    // No pending cleanup or scheduler lease belongs to the launcher.
    #[cfg(unix)]
    {
        use std::os::unix::process::CommandExt;
        Err(cargo.exec())
    }
    #[cfg(not(unix))]
    Ok(exit(cargo.status()?))
}

fn development(args: &[OsString]) -> io::Result<ExitCode> {
    let profile = match args.first().and_then(|s| s.to_str()) {
        Some("test") => "test",
        Some("build" | "run") => "dev",
        _ => {
            return Err(io::Error::other(
                "use skyforge dev <test|build|run> with nightly Cranelift",
            ))
        }
    };
    for flag in args.iter().take_while(|a| *a != "--") {
        let s = flag.to_string_lossy();
        let release_short = s
            .strip_prefix('-')
            .filter(|s| !s.starts_with('-'))
            .is_some_and(|s| {
                s.chars()
                    .take_while(|c| !matches!(c, 'p' | 'j' | 'F' | 'Z'))
                    .any(|c| c == 'r')
            });
        if s == "--release" || s == "--profile" || s.starts_with("--profile=") || release_short {
            return Err(io::Error::other(
                "development codegen does not support release or custom profiles",
            ));
        }
    }
    // Cargo fingerprints profile backend settings. Keep the user's selected
    // nightly and let Cargo choose the right host build-script backend.
    let mut cmd = Command::new(variable("CARGO").unwrap_or_else(|| "cargo".into()));
    schedule(&mut cmd)?;
    cmd.env("SKYFORGE_SYSTEM", "1")
        .env("SKYFORGE_BUILD", process::id().to_string())
        .args(["-Zcodegen-backend", "--config"])
        .arg(format!("profile.{profile}.codegen-backend=\"cranelift\""))
        .args(args);
    Ok(exit(cmd.status()?))
}

fn session_args(args: &[OsString], detached: bool) -> bool {
    // Keep automatic entry deliberately narrow. In particular, never
    // interpret a test-harness argument as a Cargo option.
    let mut frozen = false;
    let mut locked = false;
    let mut offline = false;
    let mut flags = args[1..].iter();
    while let Some(arg) = flags.next() {
        match arg.to_str() {
            Some("--frozen") => frozen = true,
            Some("--locked") => locked = true,
            Some("--offline") => offline = true,
            Some("--test" | "--bin" | "--package" | "-p") => {
                if !flags.next().and_then(|a| a.to_str()).is_some_and(|s| {
                    !s.is_empty()
                        && !s.starts_with('-')
                        && s.bytes()
                            .all(|b| b.is_ascii_alphanumeric() || matches!(b, b'_' | b'-'))
                }) {
                    return false;
                }
            }
            Some(
                "--no-run" | "--release" | "--lib" | "--workspace" | "--tests" | "--no-fail-fast",
            ) => {}
            _ => return false,
        }
    }
    detached || frozen || (offline && locked)
}

#[test]
fn automatic_sessions_keep_interactive_repeat_frozen_and_reject_unknown_options() {
    let eligible = |args: &str| {
        session_args(
            &args
                .split_whitespace()
                .map(OsString::from)
                .collect::<Vec<_>>(),
            true,
        )
    };
    assert!(eligible("test --release --frozen --lib --no-run"));
    assert!(eligible("test --release --no-run"));
    assert!(eligible("test --offline --locked --tests"));
    assert!(eligible("test --locked --no-run"));
    assert!(eligible("test --locked"));
    assert!(!eligible("test -- --no-run"));
    assert!(eligible("test --release"));
    assert!(eligible("test"));
    assert!(eligible("test --no-fail-fast"));
    assert!(!session_args(&["test".into(), "--release".into()], false));
    assert!(session_args(&["test".into(), "--frozen".into()], false));
    assert!(!eligible("test -- --frozen"));
    assert!(eligible("test --frozen --test integration_suite --no-run"));
    assert!(eligible("test -p tools --bin rg --release --no-run"));
    assert!(eligible("test --package core-utils --lib"));
    assert!(!eligible("test --bin --no-run"));
    assert!(!eligible("test -p other:0.1"));
    assert!(!eligible("test --bin *"));
    assert!(!eligible("test --frozen --test --no-run"));
    assert!(!eligible("test --frozen --target my-target"));
}

fn fingerprint(s: impl Hash) -> u64 {
    let mut h = DefaultHasher::new();
    s.hash(&mut h);
    h.finish().max(1)
}

fn value<'a>(args: &'a [impl AsRef<OsStr>], flag: &str) -> Option<&'a OsStr> {
    args.windows(2)
        .find(|w| w[0].as_ref() == flag)
        .map(|w| w[1].as_ref())
}

// Only gate likely cacheable dependency libraries. We intentionally do not
// predict hits: the inner wrapper must validate all inputs independently.
fn cache_gate(args: &[OsString], wrapper: Option<&OsStr>) -> u64 {
    if wrapper.and_then(|w| Path::new(w).file_stem()) != Some(OsStr::new("sccache"))
        || env::var_os("CARGO_PRIMARY_PACKAGE").is_some()
        || !matches!(
            value(args, "--crate-type").and_then(OsStr::to_str),
            Some("lib" | "rlib")
        )
        || args
            .iter()
            .any(|s| s == "--test" || s.to_string_lossy().contains("incremental="))
    {
        return 0;
    }
    fingerprint((
        value(args, "--crate-name"),
        env::var_os("CARGO_PKG_VERSION"),
        value(args, "--target"),
        args.iter()
            .find(|s| s.to_string_lossy().starts_with("extra-filename=")),
    ))
}

fn links_executable(args: &[impl AsRef<OsStr>]) -> bool {
    let executable = args.iter().any(|a| a.as_ref() == "--test")
        || (value(args, "--crate-type") == Some(OsStr::new("bin")) && !build_script(args));
    executable
        && args.iter().any(|arg| {
            arg.as_ref()
                .to_str()
                .and_then(|a| a.strip_prefix("--emit="))
                .is_some_and(|list| list.split(',').any(|kind| kind == "link"))
        })
}

fn build_script(args: &[impl AsRef<OsStr>]) -> bool {
    value(args, "--crate-name")
        .is_some_and(|name| name.as_encoded_bytes().starts_with(b"build_script_"))
}

/// The opt-in compiler can take the same lease without a wrapper process.
/// Cargo probes have no output directory. The driver holds the stream until
/// publication, and borrows a separate link slot only for executable links.
/// Pass the original compiler arguments excluding argv[0].
pub fn native_lease(args: &[String]) -> io::Result<Option<(std::net::TcpStream, Option<String>)>> {
    native_lease_for(args, 0)
}

#[doc(hidden)]
pub fn native_lease_for(
    args: &[String],
    cold_key: u64,
) -> io::Result<Option<(std::net::TcpStream, Option<String>)>> {
    let expanded = args::cargo_file(args);
    let args = expanded.as_deref().unwrap_or(args);
    if !args.iter().any(|a| a == "--out-dir") || !args.iter().any(|a| a == "--crate-name") {
        return Ok(None);
    }
    let owner = fingerprint(
        variable("SKYFORGE_BUILD").or_else(|| env::current_dir().ok().map(|p| p.into_os_string())),
    );
    let lease = broker::acquire(owner, cold_key, false, cold_key != 0)?;
    let link = if links_executable(args) {
        Some(format!("{}:{owner}", lease.peer_addr()?.port()))
    } else {
        None
    };
    Ok(Some((lease, link)))
}

fn trace_tag() -> String {
    env::var("SKYFORGE_TRACE_TAG")
        .ok()
        .filter(|s| !s.is_empty() && s.len() <= 64 && s.bytes().all(|b| b.is_ascii_alphanumeric()))
        .map(|s| format!(" tag={s}"))
        .unwrap_or_default()
}

fn wrapper(compiler: &OsStr, original: &[OsString]) -> io::Result<ExitCode> {
    let inner = variable("SKYFORGE_INNER_WRAPPER");
    if inner.as_deref().is_some_and(is_self) {
        return Err(io::Error::other("recursive SKYFORGE_INNER_WRAPPER"));
    }
    let expanded = args::cargo_file(original);
    let args = expanded.as_deref().unwrap_or(original);
    let compiling = value(args, "--crate-name").is_some()
        && value(args, "--out-dir").is_some()
        && env::var_os("SKYFORGE_IN_COMPILER").is_none();
    let mut plan = if compiling {
        match share::Plan::prepare(compiler, args) {
            Ok(p) => p,
            Err(e) => {
                eprintln!("skyforge: {e}, using local incremental state");
                None
            }
        }
    } else {
        None
    };

    // Map only otherwise unredirected inputs. Local incremental targets
    // already carry the complete mapping. Never override Cargo's rustflags.
    let mapped = if compiling && plan.is_none() {
        share::dependency_args(args)
    } else {
        None
    };
    let sccache = inner
        .as_deref()
        .is_some_and(|p| Path::new(p).file_stem() == Some(OsStr::new("sccache")));
    // A Windows command that already needed Cargo's argument file can
    // overflow again when sccache expands it for its dep-info probe.
    let mut bypass = sccache
        && ((cfg!(windows) && expanded.is_some())
            || args.iter().any(|s| {
                let arg = s.to_string_lossy();
                arg.starts_with("incremental=") || arg.starts_with("-Cincremental=")
            }));
    let mut cmd = if let Some(w) = inner.as_ref().filter(|_| !bypass) {
        let mut c = Command::new(w);
        c.arg(compiler);
        c
    } else {
        Command::new(compiler)
    };
    #[cfg(any(windows, target_os = "linux"))]
    let routed = if compiling && (inner.is_none() || bypass) && expanded.is_none() {
        if let Some(driver) = runtime::partition_driver(compiler, args, plan.is_some()) {
            cmd = driver;
            if let Some(plan) = &mut plan {
                plan.use_partition_driver();
            }
            true
        } else {
            false
        }
    } else {
        false
    };
    #[cfg(not(any(windows, target_os = "linux")))]
    let routed = false;
    if cfg!(windows)
        && sccache
        && !bypass
        && mapped
            .as_ref()
            .is_some_and(|argv| args::overlong(&cmd, argv, None))
    {
        cmd = Command::new(compiler);
        bypass = true;
    }
    // sccache can still serve registry dependencies when Cargo forces
    // incremental compilation on local crates.
    if sccache && !bypass {
        // sccache 0.18 exits before checking rustc args when these
        // Cargo switches are 1. Cargo has already consumed them.
        for key in ["CARGO_INCREMENTAL", "CARGO_BUILD_INCREMENTAL"] {
            if variable(key).as_deref() == Some(OsStr::new("1")) {
                cmd.env_remove(key);
            }
        }
    }
    let trace = compiling && variable("SKYFORGE_TRACE").is_some();
    let report = compiling.then(explain::destination).flatten();
    let measure = trace || report.is_some();
    let mut start = measure.then(std::time::Instant::now);
    let mut setup_wait = std::time::Duration::ZERO;
    let cost = if compiling && (inner.is_none() || bypass) {
        broker::cost_key(args)
    } else {
        0
    };
    let mut prepared = None;

    // Cargo probes rustc for target information before any real compilation.
    let _lease = if compiling {
        let owner = fingerprint(
            variable("SKYFORGE_BUILD")
                .or_else(|| env::current_dir().ok().map(|p| p.into_os_string())),
        );
        let seed = plan.as_ref().is_some_and(|p| p.cold_key != 0);
        let key = plan
            .as_ref()
            .map_or_else(|| cache_gate(args, inner.as_deref()), |p| p.cold_key);
        cmd.env("SKYFORGE_IN_COMPILER", "1");
        let heavy = links_executable(args);
        let phased = heavy
            && (inner.is_none() || bypass)
            && (routed || runtime::phased(compiler))
            && variable("SKYFORGE_PHASE_LINK").map_or(routed, |v| v == "1");
        prepared = plan.as_mut().and_then(|p| {
            let setup = p.setup_key()?;
            let begin = measure.then(std::time::Instant::now);
            // Release before requesting compiler capacity, even on a
            // single-slot broker. Scheduling failure uses normal admission.
            let _guard = broker::acquire(owner, setup, false, false).ok()?;
            setup_wait = begin.map_or(std::time::Duration::ZERO, |b| b.elapsed());
            if let Some(begin) = begin.filter(|_| trace) {
                eprintln!(
                    "skyforge: measurements seed_queue_us={}",
                    begin.elapsed().as_micros()
                );
            }
            // admit can prepare a directory without returning a driver
            // argument. Remember either result to avoid a second attempt.
            let seed = p.admit(cmd.get_program());
            start = measure.then(std::time::Instant::now);
            Some(seed)
        });
        match broker::acquire_cost(owner, key, heavy && !phased, seed, cost) {
            Ok(lease) => {
                if phased {
                    // A private argument cannot leak to a nested compiler or env!().
                    cmd.arg(format!(
                        "--skyforge-link={}:{owner}",
                        lease.peer_addr()?.port()
                    ));
                }
                Some(lease)
            }
            Err(e) if e.kind() == io::ErrorKind::InvalidInput => return Err(e),
            Err(e) if variable("SKYFORGE_STRICT").as_deref() == Some(OsStr::new("1")) => {
                return Err(e)
            }
            Err(e) => {
                eprintln!("skyforge: {e}, continuing without scheduling");
                None
            }
        }
    } else {
        None
    };
    let admission = start.map(|s| s.elapsed());
    // Keep a rewritten response file alive until the compiler exits.
    let _response = if let Some(p) = &mut plan {
        let seed = prepared.unwrap_or_else(|| p.admit(cmd.get_program()));
        match args::Response::append(&mut cmd, &p.args, expanded.is_some(), seed.as_deref()) {
            Ok(file) => file,
            Err(e) => {
                p.finish(false);
                plan = None;
                eprintln!("skyforge: {e}, using local incremental state");
                cmd.args(original);
                None
            }
        }
    } else if let Some(mapped) = &mapped {
        args::Response::append(&mut cmd, mapped, expanded.is_some(), None)?
    } else {
        cmd.args(original);
        None
    };
    #[cfg(windows)]
    let mut sample = None;
    let result = if admission.is_some() || cost != 0 {
        let child = std::time::Instant::now();
        #[cfg(windows)]
        let measured = resources::run(&mut cmd);
        #[cfg(not(windows))]
        let measured = cmd.status().map(|status| (status, ""));
        measured.map(|(status, fields)| {
            #[cfg(windows)]
            if cost != 0 && status.success() {
                sample = resources::sample(&fields, child.elapsed());
            }
            if let Some(dir) = report {
                explain::record(
                    dir,
                    admission.unwrap_or_default() + setup_wait,
                    child.elapsed(),
                    &fields,
                    plan.is_some(),
                    routed,
                    _lease.is_none(),
                );
            }
            if let Some(admission) = admission.filter(|_| trace) {
                eprintln!(
                    "skyforge: metrics admission_us={} child_us={} {fields}{}",
                    admission.as_micros(),
                    child.elapsed().as_micros(),
                    trace_tag()
                );
            }
            status
        })
    } else {
        cmd.status()
    };
    // Hold the scheduler lease until publication or cleanup, including on
    // failure to spawn the compiler.
    if let Some(plan) = &plan {
        plan.finish(result.as_ref().is_ok_and(ExitStatus::success));
    }
    #[cfg(windows)]
    if let (Some(lease), Some(sample)) = (_lease.as_ref(), sample) {
        broker::report(lease, sample);
    }
    result.map(exit)
}

fn run<T>(reserve: fn(&mut Command) -> T) -> io::Result<ExitCode> {
    let args: Vec<_> = env::args_os().skip(1).collect();
    match args.first().and_then(|s| s.to_str()) {
        Some("--skyforge-host") if args.len() >= 3 => {
            persistent::host(&args[1], &args[2..], reserve)
        }
        Some("--skyforge-broker") => {
            broker::serve()?;
            Ok(ExitCode::SUCCESS)
        }
        Some("skyforge") => subcommand(&args[1..], reserve),
        _ if runtime::direct() => subcommand(&args, reserve),
        None | Some("--version" | "-V" | "-h" | "--help") => subcommand(&args, reserve),
        _ => wrapper(&args[0], &args[1..]),
    }
}
pub fn main() -> ExitCode {
    prepared_main(|_| ())
}

/// Let the native launcher attach resources owned by the process that
/// actually spawns Cargo, including a one-shot foreground build.
#[doc(hidden)]
pub fn prepared_main<T>(reserve: fn(&mut Command) -> T) -> ExitCode {
    run(reserve).unwrap_or_else(|e| {
        eprintln!("skyforge: {e}");
        ExitCode::FAILURE
    })
}
