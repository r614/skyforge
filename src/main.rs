#![forbid(unsafe_code)]
mod broker;
use std::{
    env,
    ffi::{OsStr, OsString},
    hash::{DefaultHasher, Hash, Hasher},
    io,
    path::Path,
    process::{self, Command, ExitCode, ExitStatus},
};

const HELP: &str = "cargo skyforge <cargo-command> [arguments...]
cargo skyforge status

Examples:
  cargo skyforge test --release
  cargo skyforge check --workspace

Set SKYFORGE_JOBS to cap active compiler wrappers across builds.
The coordinator starts on demand and stops after 10 seconds idle.
For ordinary cargo commands set RUSTC_WRAPPER=cargo-skyforge.";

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

fn subcommand(args: &[OsString]) -> io::Result<ExitCode> {
    match args.first().and_then(|v| v.to_str()) {
        None | Some("help" | "-h" | "--help") => {
            println!("{HELP}");
            return Ok(ExitCode::SUCCESS);
        }
        Some("-V" | "--version") => {
            println!("cargo-skyforge {}", env!("CARGO_PKG_VERSION"));
            return Ok(ExitCode::SUCCESS);
        }
        Some("status") => {
            broker::status()?;
            return Ok(ExitCode::SUCCESS);
        }
        _ => {}
    }
    let mut cargo = Command::new(variable("CARGO").unwrap_or_else(|| "cargo".into()));
    if let Some(wrapper) = variable("RUSTC_WRAPPER").filter(|w| !is_self(w)) {
        cargo.env("SKYFORGE_INNER_WRAPPER", wrapper);
    }
    cargo
        .env("RUSTC_WRAPPER", env::current_exe()?)
        .env("SKYFORGE_BUILD", process::id().to_string())
        .args(args);
    // Also bound per-build jobserver parallelism unless explicitly configured.
    if variable("CARGO_BUILD_JOBS").is_none() {
        cargo.env("CARGO_BUILD_JOBS", broker::limit()?.to_string());
    }
    Ok(exit(cargo.status()?))
}

fn fingerprint(s: impl Hash) -> u64 {
    let mut h = DefaultHasher::new();
    s.hash(&mut h);
    h.finish().max(1)
}

fn value<'a>(args: &'a [OsString], flag: &str) -> Option<&'a OsStr> {
    args.windows(2)
        .find(|w| w[0] == flag)
        .map(|w| w[1].as_os_str())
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

fn links_executable(args: &[OsString]) -> bool {
    let executable = args.iter().any(|a| a == "--test")
        || (value(args, "--crate-type") == Some(OsStr::new("bin"))
            && value(args, "--crate-name") != Some(OsStr::new("build_script_build")));
    executable
        && args.iter().any(|arg| {
            arg.to_str()
                .and_then(|a| a.strip_prefix("--emit="))
                .is_some_and(|list| list.split(',').any(|kind| kind == "link"))
        })
}

fn wrapper(compiler: &OsStr, args: &[OsString]) -> io::Result<ExitCode> {
    let inner = variable("SKYFORGE_INNER_WRAPPER");
    if inner.as_deref().is_some_and(is_self) {
        return Err(io::Error::other("recursive SKYFORGE_INNER_WRAPPER"));
    }
    let mut cmd = if let Some(w) = &inner {
        let mut c = Command::new(w);
        c.arg(compiler);
        c
    } else {
        Command::new(compiler)
    };
    cmd.args(args);
    // Cargo probes rustc for target information before any real compilation.
    let _lease = if value(args, "--crate-name").is_some()
        && value(args, "--out-dir").is_some()
        && env::var_os("SKYFORGE_IN_COMPILER").is_none()
    {
        let owner = fingerprint(
            variable("SKYFORGE_BUILD")
                .or_else(|| env::current_dir().ok().map(|p| p.into_os_string())),
        );
        let key = cache_gate(args, inner.as_deref());
        cmd.env("SKYFORGE_IN_COMPILER", "1");
        match broker::acquire(owner, key, links_executable(args)) {
            Ok(lease) => Some(lease),
            Err(e) if e.kind() == io::ErrorKind::InvalidInput => return Err(e),
            Err(e) => {
                eprintln!("skyforge: {e}, continuing without scheduling");
                None
            }
        }
    } else {
        None
    };
    Ok(exit(cmd.status()?))
}

fn run() -> io::Result<ExitCode> {
    let args: Vec<_> = env::args_os().skip(1).collect();
    match args.first().and_then(|s| s.to_str()) {
        Some("--skyforge-broker") => {
            broker::serve()?;
            Ok(ExitCode::SUCCESS)
        }
        Some("skyforge") => subcommand(&args[1..]),
        None | Some("--version" | "-V" | "-h" | "--help") => subcommand(&args),
        _ => wrapper(&args[0], &args[1..]),
    }
}
fn main() -> ExitCode {
    run().unwrap_or_else(|e| {
        eprintln!("skyforge: {e}");
        ExitCode::FAILURE
    })
}
