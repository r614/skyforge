//! Cross-worktree compilation. Only rustc owns the dep graph, cache validity,
//! private working directories, publication protocol and codegen work products.
//! We select a *candidate* incremental history. We never skip a compiler.
use crate::{fingerprint, value, variable};
use std::{
    env,
    ffi::{OsStr, OsString},
    fs, io,
    path::{Path, PathBuf},
    process::Command,
};

const VERSION: &str = "skyforge/v2";
const MAPS: &str = "SKYFORGE_INTERNAL_ROOTS";
const ROOT: &str = "SKYFORGE_INTERNAL_SOURCE";
const STORE: &str = "SKYFORGE_INTERNAL_STORE";

fn git(args: &[&str]) -> io::Result<String> {
    let out = Command::new("git").args(args).output()?;
    if !out.status.success() {
        return Err(io::Error::other(
            "shared builds require a local Git checkout",
        ));
    }
    String::from_utf8(out.stdout)
        .map_err(|_| io::Error::other("non-UTF-8 Git paths are unsupported"))
}

fn native(path: &str) -> PathBuf {
    if cfg!(windows) {
        PathBuf::from(path.replace('/', "\\"))
    } else {
        PathBuf::from(path)
    }
}

pub struct Repo {
    root: PathBuf,
    store: PathBuf,
    roots: Vec<PathBuf>,
}

impl Repo {
    pub fn discover() -> io::Result<Self> {
        let paths = git(&[
            "rev-parse",
            "--path-format=absolute",
            "--show-toplevel",
            "--git-common-dir",
        ])?;
        let [root, common]: [&str; 2] = paths
            .lines()
            .collect::<Vec<_>>()
            .try_into()
            .map_err(|_| io::Error::other("expected Git root and common directory"))?;
        let root = native(root);
        let store = native(common).join(VERSION);
        if !root.is_absolute() || !store.is_absolute() {
            return Err(io::Error::other("expected absolute Git paths"));
        }
        let list = git(&["worktree", "list", "--porcelain", "-z"])?;
        let mut roots: Vec<_> = list
            .split('\0')
            .filter_map(|s| s.strip_prefix("worktree "))
            .map(native)
            .collect();
        // Reserve stable agent directories before their Git worktrees exist.
        // Every participating process must see the same absolute paths.
        if let Some(reserved) = variable("SKYFORGE_WORKTREES") {
            roots.extend(env::split_paths(&reserved));
        }
        // Preserve the order returned by a common sort even for paths
        // containing spaces. Never infer roots from arbitrary worktree files.
        if !roots.contains(&root) {
            roots.push(root.clone());
        }
        roots.sort();
        roots.dedup();
        if roots.iter().any(|p| {
            !p.is_absolute()
                || p.parent().is_none()
                || p.as_os_str().to_string_lossy().contains('=')
        }) {
            return Err(io::Error::other(
                "worktree path cannot be represented by rustc path mapping",
            ));
        }
        Ok(Self { root, store, roots })
    }

    pub fn configure(&self, cmd: &mut Command, args: &[OsString]) -> io::Result<()> {
        if args
            .iter()
            .take_while(|s| *s != "--")
            .any(|s| s == "--target-dir" || s.to_string_lossy().starts_with("--target-dir="))
        {
            return Err(io::Error::other(
                "shared builds reserve their own target directory; omit --target-dir",
            ));
        }
        let maps = env::join_paths(&self.roots).map_err(io::Error::other)?;
        // Keep fingerprints for unremapped Cargo builds separate. Never write
        // binaries, build scripts or Cargo's target lock to a common directory.
        cmd.env("CARGO_TARGET_DIR", self.root.join("target/skyforge"))
            .env("CARGO_BUILD_BUILD_DIR", self.root.join("target/skyforge"))
            .env("CARGO_INCREMENTAL", "1")
            .env(STORE, &self.store)
            .env(ROOT, &self.root)
            .env(MAPS, maps);
        Ok(())
    }

    fn for_wrapper() -> io::Result<Option<Self>> {
        if let (Some(root), Some(store), Some(roots)) =
            (variable(ROOT), variable(STORE), variable(MAPS))
        {
            return Ok(Some(Self {
                root: root.into(),
                store: store.into(),
                roots: env::split_paths(&roots).collect(),
            }));
        }
        if enabled() {
            return Self::discover().map(Some);
        }
        Ok(None)
    }
    pub fn stats(&self) -> io::Result<()> {
        let mut stats = Stats::default();
        if self.store.exists() {
            stats.visit(&self.store)?;
        }
        println!(
            "store={}\nroots={} histories={} sessions={} objects={} bitcode={} logical_bytes={}",
            self.store.display(),
            self.roots.len(),
            stats.histories,
            stats.sessions,
            stats.objects,
            stats.bitcode,
            stats.bytes
        );
        Ok(())
    }
}

pub fn enabled() -> bool {
    variable("SKYFORGE_SHARE").as_deref() == Some(OsStr::new("1"))
}

#[derive(Default)]
struct Stats {
    histories: u64,
    sessions: u64,
    objects: u64,
    bitcode: u64,
    bytes: u64,
}
impl Stats {
    fn visit(&mut self, path: &Path) -> io::Result<()> {
        let entries = match fs::read_dir(path) {
            Err(e) if e.kind() == io::ErrorKind::NotFound => return Ok(()),
            r => r?,
        };
        for item in entries.flatten() {
            let Ok(kind) = item.file_type() else { continue };
            let path = item.path();
            if kind.is_dir() {
                if item.file_name().to_string_lossy().ends_with("-working") {
                    continue;
                }
                if item.file_name().to_string_lossy().starts_with("unit-") {
                    self.histories += 1;
                }
                self.visit(&path)?;
            } else if kind.is_file() {
                if item.file_name() == "dep-graph.bin" {
                    self.sessions += 1;
                }
                match path.extension().and_then(OsStr::to_str) {
                    Some("o" | "obj") => self.objects += 1,
                    Some("bc") => self.bitcode += 1,
                    _ => {}
                }
                self.bytes += item.metadata().map_or(0, |m| m.len());
            }
        }
        Ok(())
    }
}

pub struct Plan {
    pub args: Vec<OsString>,
    pub dir: PathBuf,
    pub cold_key: u64,
}

fn has_seed(dir: &Path) -> bool {
    let Ok(crates) = fs::read_dir(dir) else {
        return false;
    };
    crates.flatten().any(|krate| {
        let Ok(sessions) = fs::read_dir(krate.path()) else {
            return false;
        };
        sessions.flatten().any(|d| {
            let name = d.file_name();
            let name = name.to_string_lossy();
            name.starts_with("s-")
                && !name.ends_with("-working")
                && d.path().join("dep-graph.bin").is_file()
        })
    })
}

impl Plan {
    pub fn prepare(compiler: &OsStr, args: &[OsString]) -> io::Result<Option<Self>> {
        // Only redirect existing Cargo-supplied incremental flags on local
        // packages. Do not force -Cincremental on registry crates or probes.
        let Some(idx) = args
            .windows(2)
            .position(|pair| {
                pair[0] == "-C" && pair[1].to_string_lossy().starts_with("incremental=")
            })
            .map(|i| i + 1)
        else {
            return Ok(None);
        };
        if value(args, "--crate-name") == Some(OsStr::new("build_script_build"))
            || value(args, "--crate-type") == Some(OsStr::new("proc-macro"))
            || args
                .iter()
                .any(|arg| arg.to_string_lossy().starts_with("--remap-path-prefix"))
        {
            return Ok(None);
        }
        let Some(repo) = Repo::for_wrapper()? else {
            return Ok(None);
        };
        let Some(pkg) = variable("CARGO_MANIFEST_DIR").map(PathBuf::from) else {
            return Ok(None);
        };
        let Ok(relative) = pkg.strip_prefix(&repo.root) else {
            return Ok(None);
        };
        let cwd = env::current_dir()?;
        if !cwd.starts_with(&repo.root) {
            return Ok(None);
        }
        let Some(suffix) = args
            .iter()
            .find(|a| a.to_string_lossy().starts_with("extra-filename="))
        else {
            return Ok(None);
        };
        let Some(name) = value(args, "--crate-name") else {
            return Ok(None);
        };
        let kinds: Vec<_> = args
            .iter()
            .filter(|s| {
                let arg = s.to_string_lossy();
                [
                    "opt-level=",
                    "panic=",
                    "debuginfo=",
                    "target-cpu=",
                    "target-feature=",
                    "codegen-units=",
                    "--emit=",
                    "metadata=",
                ]
                .iter()
                .any(|p| arg.starts_with(p))
            })
            .collect();
        let unit = fingerprint((
            compiler,
            variable("RUSTUP_TOOLCHAIN"),
            relative,
            name,
            suffix,
            value(args, "--target"),
            value(args, "--crate-type"),
            args.iter().any(|s| s == "--test"),
            kinds,
        ));
        let dir = repo.store.join(format!("unit-{unit:016x}"));
        fs::create_dir_all(&dir)?;
        let mut changed = args.to_vec();
        let mut incr = OsString::from("incremental=");
        incr.push(&dir);
        changed[idx] = incr;
        // The entire list must be identical, including order. Supplying just
        // the active root changes rustc's command-line fingerprint each time.
        for root in repo.roots {
            let mut map = OsString::from("--remap-path-prefix=");
            map.push(root);
            map.push("=/skyforge/src");
            changed.push(map);
        }
        let cold_key = if has_seed(&dir) { 0 } else { fingerprint(&dir) };
        Ok(Some(Self {
            args: changed,
            dir,
            cold_key,
        }))
    }

    pub fn trace(&self) {
        if variable("SKYFORGE_TRACE").is_some() {
            let state = if has_seed(&self.dir) {
                "candidate"
            } else {
                "cold"
            };
            eprintln!("skyforge: {state} {}", self.dir.display());
        }
    }
}
