//! Only explicit sessions and the experimental distribution use a colocated
//! compiler. Normal commands follow the project's Cargo and rustc.
use crate::variable;
use std::{
    env,
    ffi::{OsStr, OsString},
    fs, io,
    path::{Path, PathBuf},
    process::Command,
};

const BUNDLE: Option<&str> = option_env!("SKYFORGE_BUNDLE_HOST");
const INSTALLED: &str = concat!(".skyforge-compiler-", env!("CARGO_PKG_VERSION"));
const MARKER: &str = "skyforge-partition-v2";
const SESSION: &str = "skyforge-session-v3";
const NATIVE_SESSION: &str = "skyforge-native-session-v1";

pub fn prepared() -> bool {
    env::current_exe().is_ok_and(|exe| component(&exe).join(SESSION).is_file())
}

fn installed(exe: &Path) -> PathBuf {
    exe.with_file_name(INSTALLED)
}

fn component(exe: &Path) -> PathBuf {
    let local = exe.with_file_name(MARKER);
    if local.is_file() || exe.with_file_name(binary("skyforge-rustc")).is_file() {
        exe.parent().unwrap().to_owned()
    } else {
        installed(exe)
    }
}

pub fn component_status() -> io::Result<()> {
    let dir = component(&env::current_exe()?);
    if dir.join(MARKER).is_file() && dir.join(binary("skyforge-rustc")).is_file() {
        println!(
            "Prepared driver present at {}. Selection depends on Cargo's compiler and flags.",
            dir.display()
        );
    } else {
        println!("Standard wrapper. No prepared partition driver detected.");
    }
    Ok(())
}

pub fn install(source: Option<&Path>) -> io::Result<()> {
    let dir = installed(&env::current_exe()?);
    let source = match source {
        Some(path) => path.canonicalize()?,
        None if !env!("SKYFORGE_RELEASE_REV").is_empty() => PathBuf::new(),
        None => {
            return Err(io::Error::other(
                "local build: supply a trusted prepared directory",
            ))
        }
    };
    let status = Command::new(if cfg!(windows) { "python" } else { "python3" })
        .args(["-I", "-c", include_str!("install.py")])
        .arg(source)
        .arg(&dir)
        .arg(env!("CARGO_PKG_VERSION"))
        .arg(env!("SKYFORGE_RELEASE_REV"))
        .status()?;
    if !status.success() {
        return Err(io::Error::other("component installation failed"));
    }
    println!("Installed compiler component at {}", dir.display());
    Ok(())
}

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
    env::current_exe().map(wrapper_path)
}

fn wrapper_path(mut exe: PathBuf) -> PathBuf {
    match exe.file_stem().and_then(OsStr::to_str) {
        Some("skyforge-rustc") => {
            // A prepared tree keeps all binaries together. An installed driver
            // lives one level below the CLI and its coordinator. Never search
            // PATH or arbitrary ancestors for an executable to start.
            if exe.parent().and_then(Path::file_name) == Some(OsStr::new(INSTALLED)) {
                exe.pop();
            }
        }
        Some("skyforge") => {}
        _ => return exe,
    }
    exe.set_file_name(binary("cargo-skyforge"));
    exe
}

#[test]
fn coordinator_lives_beside_the_cli_in_both_layouts() {
    let bin = Path::new("a path with spaces").join("bin");
    let cli = bin.join(binary("skyforge"));
    let wrapper = bin.join(binary("cargo-skyforge"));
    let driver = binary("skyforge-rustc");
    assert_eq!(wrapper_path(cli.clone()), wrapper);
    assert_eq!(wrapper_path(wrapper.clone()), wrapper);
    assert_eq!(wrapper_path(bin.join(&driver)), wrapper);
    assert_eq!(wrapper_path(installed(&cli).join(&driver)), wrapper);
    let other = bin.join(format!("{INSTALLED}-other"));
    assert_eq!(
        wrapper_path(other.join(driver)),
        other.join(binary("cargo-skyforge"))
    );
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

// One foreground session fixes the invocation and environment. Do all
// toolchain checks once, before Cargo loads the workspace or runs any code.
pub fn session(args: &[OsString]) -> io::Result<Command> {
    checked_session(args, false)
}

pub fn persistent_session(args: &[OsString], detached: bool) -> io::Result<Command> {
    let explicit = args.first().is_some_and(|s| s == "share");
    let args = if explicit { &args[1..] } else { args };
    // This hidden switch is also a protocol check. An older Cargo must
    // reject the command before it can launch a test in a detached host.
    let mut foreground;
    let args = if !detached || args.iter().any(|s| s == "--no-run") {
        args
    } else {
        foreground = args.to_vec();
        foreground.insert(1, "--skyforge-foreground".into());
        &foreground
    };
    let mut cmd = checked_session(args, variable("SKYFORGE_PERSIST").is_none())?;
    if explicit || crate::share::enabled() {
        crate::share::Repo::discover()?.configure(&mut cmd, args, false)?;
        cmd.env("SKYFORGE_INTERNAL_SESSION_SHARE", "1");
    }
    // The deeper MSVC experiment has its own session marker. It cannot
    // substitute a compiler in the ordinary wrapper. Keep explicit
    // foreground session experiments independent of these defaults.
    if args.iter().any(|s| s == "--release")
        && Path::new(cmd.get_program())
            .with_file_name(NATIVE_SESSION)
            .is_file()
        && variable("SKYFORGE_MSVC_INCREMENTAL").is_none()
        && variable("SKYFORGE_OBJECT_STAGE").is_none()
    {
        for (key, value) in [
            ("SKYFORGE_BATCH_CGU", "borrow"),
            ("SKYFORGE_CGU_GROUPS", "auto"),
            ("SKYFORGE_FUNCTIONS", "auto"),
        ] {
            if variable(key).is_none() {
                cmd.env(key, value);
            }
        }
        if variable("SKYFORGE_GRAPH_WRITES").as_deref() == Some(OsStr::new("checkpoint"))
            && variable("SKYFORGE_BORROW_BITCODE").is_none()
        {
            cmd.env("SKYFORGE_BORROW_BITCODE", "1");
        }
    }
    Ok(cmd)
}

fn checked_session(args: &[OsString], automatic: bool) -> io::Result<Command> {
    const REV: &str = "commit-hash: 20ddd01716a87c0fcf06ae4752d85a4abc15bcdf";
    const CARGO_REV: &str = "commit-hash: 3acc79c0c841844675bc53a605922dbfc441e750";
    if args.first().map(OsString::as_os_str) != Some(OsStr::new("test")) {
        return Err(io::Error::other(
            "use skyforge session test --frozen [arguments]",
        ));
    }
    let exe = env::current_exe()?;
    let root = component(&exe);
    let fork = root.join(binary("skyforge-cargo"));
    let driver = root.join(binary("skyforge-rustc"));
    if !fork.is_file() || !driver.is_file() {
        return Err(io::Error::other(
            "use the prepared launcher from python tools/rustc.py --stable session-setup",
        ));
    }
    if variable("RUSTC").is_some() || variable("CARGO_BUILD_RUSTC").is_some() {
        return Err(io::Error::other(
            "session requires the standard rustc; use skyforge test for compiler overrides",
        ));
    }
    let switches = args.iter().skip(1).take_while(|s| *s != "--");
    if switches
        .into_iter()
        .any(|a| a == "--target-dir" || a.to_string_lossy().starts_with("--target-dir="))
    {
        return Err(io::Error::other(
            "sessions use a private target directory; omit --target-dir",
        ));
    }
    let sysroot = match direct_sysroot(&root) {
        Some(path) => path,
        None if automatic => return Err(io::Error::other("no matching prepared toolchain")),
        None => probe_sysroot(args, REV, CARGO_REV)?,
    };
    session_command(args, fork, driver, sysroot)
}

// Never walk past a compiler or wrapper to find a more convenient match.
// Ask rustup for the current selection unless the caller supplied its
// fully qualified toolchain and home (common for Cargo subcommands).
fn direct_sysroot(root: &Path) -> Option<PathBuf> {
    let rustc = path_tool("rustc")?;
    let cargo = match variable("CARGO") {
        Some(path) if Path::new(&path).is_absolute() => PathBuf::from(path),
        Some(_) => return None,
        None => path_tool("cargo")?,
    };
    if let Some(path) = verified(root, &rustc, &cargo) {
        return Some(path);
    }
    let proxy = rustc.with_file_name(binary("rustup"));
    if !alias(&rustc, &proxy)? {
        return None;
    }
    let cargo_proxy = cargo.parent() == proxy.parent();
    if cargo_proxy && !alias(&cargo, &proxy)? {
        return None;
    }
    let compiler = explicit_compiler().or_else(|| {
        let output = Command::new(&proxy)
            .env("RUSTUP_AUTO_INSTALL", "0")
            .args(["which", "rustc"])
            .output()
            .ok()?;
        if !output.status.success() {
            return None;
        }
        let path = PathBuf::from(std::str::from_utf8(&output.stdout).ok()?.trim_end());
        path.is_absolute().then_some(path)
    })?;
    // Both proxies use the same selection. Only accept the recorded
    // official distribution with its own Cargo present. Never follow
    // rustup's fallback Cargo for a partial or custom toolchain.
    if cargo_proxy {
        verified(root, &compiler, &compiler.with_file_name(binary("cargo")))
    } else {
        verified(root, &compiler, &cargo)
    }
}

fn explicit_compiler() -> Option<PathBuf> {
    let home = PathBuf::from(variable("RUSTUP_HOME")?);
    let selected = variable("RUSTUP_TOOLCHAIN")?;
    let host = match (env::consts::OS, env::consts::ARCH) {
        ("windows", "x86_64") if cfg!(target_env = "msvc") => "x86_64-pc-windows-msvc",
        ("linux", "x86_64") if cfg!(target_env = "gnu") => "x86_64-unknown-linux-gnu",
        _ => return None,
    };
    // Short names depend on rustup's configured default host.
    if !home.is_absolute() || selected != OsStr::new(&format!("1.100.1-{host}")) {
        return None;
    }
    Some(
        home.join("toolchains")
            .join(selected)
            .join("bin")
            .join(binary("rustc")),
    )
}

fn path_tool(name: &str) -> Option<PathBuf> {
    let file = binary(name);
    for dir in env::split_paths(&env::var_os("PATH")?) {
        if !dir.is_absolute() {
            return None;
        }
        let tool = dir.join(&file);
        match tool.symlink_metadata() {
            Err(error) if error.kind() == io::ErrorKind::NotFound => continue,
            Ok(_) => return Some(tool),
            _ => return None,
        }
    }
    None
}

fn alias(left: &Path, right: &Path) -> Option<bool> {
    #[cfg(windows)]
    {
        use crate::storage::{file_info, FileId};
        let left = fs::File::open(left).ok()?;
        let right = fs::File::open(right).ok()?;
        let id = file_info(&left).ok()?.0;
        Some(id != FileId::default() && id == file_info(&right).ok()?.0)
    }
    #[cfg(unix)]
    {
        use std::os::unix::fs::MetadataExt;
        let a = left.metadata().ok()?;
        let b = right.metadata().ok()?;
        Some(a.ino() != 0 && (a.dev(), a.ino()) == (b.dev(), b.ino()))
    }
    #[cfg(not(any(windows, unix)))]
    None
}

fn verified(root: &Path, rustc: &Path, cargo: &Path) -> Option<PathBuf> {
    let bin = rustc.parent()?;
    if cargo.parent()? != bin || bin.file_name()? != "bin" {
        return None;
    }
    let marker = if root.join(MARKER).is_file() {
        MARKER
    } else {
        NATIVE_SESSION
    };
    for (name, tool) in [(marker, rustc), (SESSION, cargo)] {
        let record = fs::read_to_string(root.join(name)).ok()?;
        let meta = tool.symlink_metadata().ok()?;
        if !meta.is_file()
            || record
                != format!(
                    "{} {}\n{}",
                    meta.len(),
                    meta.modified()
                        .ok()?
                        .duration_since(std::time::UNIX_EPOCH)
                        .ok()?
                        .as_nanos(),
                    tool.to_str()?
                )
        {
            return None;
        }
    }
    Some(bin.parent()?.to_owned())
}

fn probe_sysroot(args: &[OsString], rev: &str, cargo_rev: &str) -> io::Result<PathBuf> {
    // Independent probes. Always join the compiler probe, including when
    // Cargo fails to start, and never retain toolchain guesses between calls.
    let mut cargo_cmd = cargo(args)?;
    let (rustc, cargo) = std::thread::scope(|scope| -> io::Result<_> {
        let version = std::thread::Builder::new()
            .spawn_scoped(scope, || Command::new("rustc").arg("-vV").output())?;
        let cargo = cargo_cmd.arg("-Vv").output();
        let rustc = version
            .join()
            .map_err(|_| io::Error::other("toolchain probe failed"))??;
        Ok((rustc, cargo?))
    })?;
    if !rustc.status.success()
        || !cargo.status.success()
        || !String::from_utf8_lossy(&rustc.stdout)
            .lines()
            .any(|l| l == rev)
        || !String::from_utf8_lossy(&cargo.stdout)
            .lines()
            .any(|l| l == cargo_rev)
    {
        return Err(io::Error::other("session needs the selected Rust 1.100.1 toolchain; use skyforge test for other versions"));
    }
    let root = Command::new("rustc")
        .args(["--print", "sysroot"])
        .output()?;
    let sysroot = PathBuf::from(
        std::str::from_utf8(&root.stdout)
            .map_err(io::Error::other)?
            .trim_end(),
    );
    if !root.status.success() || !sysroot.is_absolute() {
        return Err(io::Error::other("unable to locate selected sysroot"));
    }
    Ok(sysroot)
}

fn session_command(
    args: &[OsString],
    fork: PathBuf,
    driver: PathBuf,
    sysroot: PathBuf,
) -> io::Result<Command> {
    let mut cmd = Command::new(fork);
    // Discover a trusted project group only on explicit opt-in. Cargo uses
    // a sibling target for mapped sessions, including their fingerprints.
    if variable("SKYFORGE_FRONTEND").as_deref() == Some(OsStr::new("1"))
        && variable("SKYFORGE_FRONTEND_DIR").is_none()
    {
        cmd.env(
            "SKYFORGE_FRONTEND_DIR",
            crate::share::Repo::inspect()?.frontend_store(),
        );
    }
    prepend(&mut cmd, "PATH", [sysroot.join("bin")])?;
    #[cfg(target_os = "macos")]
    prepend(&mut cmd, "DYLD_LIBRARY_PATH", [sysroot.join("lib")])?;
    #[cfg(all(unix, not(target_os = "macos")))]
    prepend(&mut cmd, "LD_LIBRARY_PATH", [sysroot.join("lib")])?;
    let split = if cfg!(all(windows, target_arch = "x86_64", target_env = "msvc")) {
        variable("SKYFORGE_TEST_RUNTIME").is_none_or(|v| v == "1")
    } else {
        cfg!(all(
            target_os = "linux",
            target_arch = "x86_64",
            target_env = "gnu"
        )) && variable("SKYFORGE_TEST_RUNTIME").as_deref() == Some(OsStr::new("1"))
    };
    cmd.args(["test", "--skyforge-session"])
        .args(&args[1..])
        .env_remove("RUSTC_BOOTSTRAP")
        .env("RUSTC", driver)
        .env("SKYFORGE_SESSION_DRIVER", "1")
        .env("SKYFORGE_TEST_RUNTIME", if split { "1" } else { "0" })
        .env("SKYFORGE_BUILD", std::process::id().to_string());
    // On glibc Linux the prepared Cargo chooses the default once it
    // has resolved the actual job count from the CLI and project config.
    if !cfg!(all(target_os = "linux", target_env = "gnu"))
        && variable("SKYFORGE_RUSTC_WORKERS").is_none()
    {
        cmd.env("SKYFORGE_RUSTC_WORKERS", "2");
    }
    if variable("SKYFORGE_NATIVE_SCHEDULE").is_none() {
        cmd.env("SKYFORGE_NATIVE_SCHEDULE", "1");
    }
    if variable("CARGO_INCREMENTAL").is_none() && variable("CARGO_BUILD_INCREMENTAL").is_none() {
        cmd.env("CARGO_INCREMENTAL", "1");
    }
    Ok(cmd)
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

// Cargo already resolved the compiler, target and flags for this unit.
// Match only a local installation prepared against that exact rustc.
#[cfg(any(windows, target_os = "linux"))]
pub fn partition_driver(compiler: &OsStr, args: &[OsString], sharing: bool) -> Option<Command> {
    if !args.iter().any(|a| a == "--test")
        && !(sharing
            && matches!(
                crate::value(args, "--crate-type").and_then(OsStr::to_str),
                Some("lib" | "rlib" | "bin")
            ))
    {
        return None;
    }
    let name = binary("rustc");
    let resolved;
    let compiler = if compiler == "rustc" || compiler == OsStr::new(&name) {
        // Direct Cargo invocations can use a bare name. Only accept the
        // first PATH entry, never skip an earlier compiler or proxy.
        resolved = env::split_paths(&env::var_os("PATH")?).next()?.join(&name);
        resolved.as_path()
    } else {
        Path::new(compiler)
    };
    if !compiler.is_absolute()
        || compiler.file_name()? != OsStr::new(&name)
        || !args
            .iter()
            .any(|a| a.to_string_lossy().starts_with("-Cincremental="))
            && !args
                .windows(2)
                .any(|a| a[0] == "-C" && a[1].to_string_lossy().starts_with("incremental="))
        || args.iter().any(|a| {
            let s = a.to_string_lossy();
            s.starts_with('@')
                || s.starts_with("-Z")
                || s.starts_with("--sysroot")
                || s.starts_with("--target")
                || s.contains("codegen-backend")
        })
        || variable("SKYFORGE_SYSTEM").as_deref() == Some(OsStr::new("1"))
        || variable("SKYFORGE_CGU_GROUPS").as_deref() == Some(OsStr::new("off"))
    {
        return None;
    }
    let exe = env::current_exe().ok()?;
    let (root, record) = match fs::read_to_string(exe.with_file_name(MARKER)) {
        Ok(record) => (exe.parent()?.to_owned(), record),
        Err(e) if e.kind() == io::ErrorKind::NotFound => {
            let dir = installed(&exe);
            let record = fs::read_to_string(dir.join(MARKER)).ok()?;
            (dir, record)
        }
        Err(_) => return None,
    };
    let meta = compiler.metadata().ok()?;
    let expected = format!(
        "{} {}\n{}",
        meta.len(),
        meta.modified()
            .ok()?
            .duration_since(std::time::UNIX_EPOCH)
            .ok()?
            .as_nanos(),
        compiler.to_str()?
    );
    let driver = root.join(binary("skyforge-rustc"));
    if record != expected || !driver.is_file() {
        return None;
    }
    let mut cmd = Command::new(driver);
    if cfg!(windows) {
        prepend(&mut cmd, "PATH", [compiler.parent()?.to_owned()]).ok()?;
    } else {
        prepend(
            &mut cmd,
            "LD_LIBRARY_PATH",
            [compiler.parent()?.parent()?.join("lib")],
        )
        .ok()?;
    }
    if variable("SKYFORGE_TRACE").is_some() {
        eprintln!("skyforge: using prepared partition driver");
    }
    Some(cmd)
}

pub fn phased(compiler: &OsStr) -> bool {
    let path = Path::new(compiler);
    path.file_stem() == Some(OsStr::new("skyforge-rustc"))
        || (BUNDLE.is_some() && (compiler == "rustc" || compiler == OsStr::new(&binary("rustc"))))
}
