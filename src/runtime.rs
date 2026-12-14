//! Only the distribution build opts into a colocated compiler. Never search
//! the project, PATH or a writable cache for a replacement toolchain.
use crate::variable;
use std::{
    env,
    ffi::{OsStr, OsString},
    fs, io,
    path::{Path, PathBuf},
    process::Command,
};

const BUNDLE: Option<&str> = option_env!("SKYFORGE_BUNDLE_HOST");

pub fn bundled() -> bool {
    BUNDLE.is_some()
}

pub fn direct() -> bool {
    env::current_exe().is_ok_and(|p| p.file_stem() == Some(OsStr::new("skyforge")))
}

fn binary(name: &str) -> String {
    format!("{name}{}", env::consts::EXE_SUFFIX)
}

pub fn wrapper() -> io::Result<PathBuf> {
    let path = env::current_exe()?;
    Ok(
        if direct() || path.file_stem() == Some(OsStr::new("skyforge-rustc")) {
            path.with_file_name(binary("cargo-skyforge"))
        } else {
            path
        },
    )
}

fn runtime() -> io::Result<PathBuf> {
    let exe = env::current_exe()?;
    let root = exe
        .parent()
        .and_then(Path::parent)
        .ok_or_else(|| io::Error::other("missing Skyforge installation root"))?;
    let host = BUNDLE.ok_or_else(|| io::Error::other("this build uses system Cargo"))?;
    let label = fs::read_to_string(root.join("skyforge-runtime"))?;
    if label.trim() != format!("skyforge-v1 {host}") {
        return Err(io::Error::other("incompatible Skyforge runtime"));
    }
    Ok(root.join("runtime"))
}

fn explicit_override(args: &[OsString], host: &str) -> bool {
    if [
        "RUSTC",
        "RUSTDOC",
        "CARGO_BUILD_RUSTC",
        "CARGO_BUILD_RUSTDOC",
    ]
    .iter()
    .any(|name| variable(name).is_some())
    {
        return true;
    }
    let mut target = variable("CARGO_BUILD_TARGET");
    let mut flags = args.iter().take_while(|a| *a != "--");
    while let Some(flag) = flags.next() {
        if flag == "--target" {
            target = flags.next().cloned();
        } else if let Some(value) = flag.to_str().and_then(|s| s.strip_prefix("--target=")) {
            target = Some(value.into());
        } else {
            continue;
        }
        if target.as_deref() != Some(OsStr::new(host)) {
            return true;
        }
    }
    target.is_some_and(|t| t != host)
}

pub fn cargo(args: &[OsString]) -> io::Result<Command> {
    let system = || Command::new(variable("CARGO").unwrap_or_else(|| "cargo".into()));
    let Some(host) = BUNDLE else {
        return Ok(system());
    };
    if variable("SKYFORGE_SYSTEM").as_deref() == Some(OsStr::new("1"))
        || explicit_override(args, host)
        || env::current_dir()?
            .ancestors()
            .any(|p| p.join("rust-toolchain.toml").is_file() || p.join("rust-toolchain").is_file())
    {
        eprintln!("skyforge: using system Cargo for the requested toolchain");
        let mut command = system();
        command.env_remove("SKYFORGE_PHASE_LINK");
        return Ok(command);
    }
    pinned(None)
}

// A child shell scopes activation to one terminal. Never edit a profile,
// registry setting or project config.
pub fn shell() -> io::Result<Command> {
    #[cfg(windows)]
    let shell = {
        let root = variable("SystemRoot")
            .map(PathBuf::from)
            .filter(|p| p.is_absolute())
            .ok_or_else(|| io::Error::other("missing SystemRoot"))?;
        let mut cmd = Command::new(root.join("System32").join("cmd.exe"));
        cmd.arg("/D");
        cmd
    };
    #[cfg(not(windows))]
    let shell = Command::new(
        variable("SHELL")
            .map(PathBuf::from)
            .filter(|p| p.is_absolute())
            .unwrap_or_else(|| PathBuf::from("/bin/sh")),
    );
    if !bundled() {
        eprintln!("Skyforge scheduling enabled until you exit.");
        return Ok(shell);
    }
    eprintln!("Skyforge shell uses the pinned host toolchain until you exit.");
    pinned(Some(shell))
}

fn pinned(shell: Option<Command>) -> io::Result<Command> {
    let root = runtime()?;
    let bin = root.join("bin");
    let cargo = bin.join(binary("cargo"));
    if !cargo.is_file() || !bin.join(binary("rustc")).is_file() {
        return Err(io::Error::other(
            "incomplete Skyforge runtime, reinstall or set SKYFORGE_SYSTEM=1",
        ));
    }
    let mut cmd = shell.unwrap_or_else(|| Command::new(&cargo));
    cmd.env("CARGO", &cargo).env("SKYFORGE_PHASE_LINK", "1");
    // Let Cargo resolve build.rustc, wrappers, rustdoc and project settings
    // as usual. Its default rustc is the bundled driver.
    prepend(&mut cmd, "PATH", [bin, root.with_file_name("bin")])?;
    if cfg!(target_os = "macos") {
        prepend(&mut cmd, "DYLD_LIBRARY_PATH", [root.join("lib")])?;
    } else if cfg!(unix) {
        prepend(&mut cmd, "LD_LIBRARY_PATH", [root.join("lib")])?;
    }
    Ok(cmd)
}

fn prepend(
    cmd: &mut Command,
    key: &str,
    prefix: impl IntoIterator<Item = PathBuf>,
) -> io::Result<()> {
    let old = env::var_os(key);
    let paths = prefix
        .into_iter()
        .chain(old.iter().flat_map(env::split_paths));
    cmd.env(key, env::join_paths(paths).map_err(io::Error::other)?);
    Ok(())
}

pub fn phased(compiler: &OsStr) -> bool {
    let path = Path::new(compiler);
    path.file_stem() == Some(OsStr::new("skyforge-rustc"))
        || (BUNDLE.is_some() && (compiler == "rustc" || compiler == OsStr::new(&binary("rustc"))))
}
