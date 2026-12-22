//! Cross-worktree compilation. Only rustc owns the dep graph, cache validity,
//! private working directories, publication protocol and codegen work products.
//! We select a *candidate* incremental history. We never skip a compiler.
use crate::{fingerprint, value, variable};
#[cfg(windows)]
mod borrow;
#[cfg(any(windows, target_os = "linux"))]
#[path = "share/borrow/frame.rs"]
mod frame;
#[cfg(any(windows, target_os = "linux"))]
mod member;
#[cfg(any(windows, target_os = "linux"))]
mod objects;
#[cfg(any(windows, target_os = "linux"))]
mod rolling;
use std::{
    env,
    ffi::{OsStr, OsString},
    fs, io,
    path::{Path, PathBuf},
    process::Command,
};

#[cfg(any(windows, target_os = "linux"))]
const PINNED_HEADER: &[u8] = b"RSIC\0\0\x1e1.100.1 (20ddd0171 2026-11-25)";

// This is a cheap structural check for the pinned compiler's own files.
// It does not authenticate the producer or replace rustc's dep tracking.
#[cfg(any(windows, target_os = "linux"))]
#[doc(hidden)]
pub fn validate_pinned_frame(mut input: fs::File, name: &OsStr) -> io::Result<()> {
    use io::Read;
    let mut header = [0; PINNED_HEADER.len()];
    input.read_exact(&mut header)?;
    let start = PINNED_HEADER.len() as u64;
    let valid = header.as_slice() == PINNED_HEADER
        && if name == "dep-graph.bin" {
            frame::graph(input, start)?
        } else {
            frame::valid(input, start, name == "query-cache.bin")?
        };
    if valid {
        Ok(())
    } else {
        Err(io::Error::new(
            io::ErrorKind::InvalidData,
            "invalid incremental frame",
        ))
    }
}

const VERSION: &str = "skyforge/v3";
const MAPS: &str = "SKYFORGE_INTERNAL_ROOTS";
const ROOT: &str = "SKYFORGE_INTERNAL_SOURCE";
const STORE: &str = "SKYFORGE_INTERNAL_STORE";
const MAP_DEPS: &str = "SKYFORGE_INTERNAL_MAP_DEPS";

fn git(args: &[&str]) -> io::Result<String> {
    let out = Command::new("git").args(args).output()?;
    if !out.status.success() {
        return Err(io::Error::other(
            "shared builds require Git or SKYFORGE_COPIES",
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

fn validate(roots: &[PathBuf]) -> io::Result<()> {
    if roots.iter().any(|p| {
        !p.is_absolute()
            || p.to_str().is_none()
            || p.components().any(|c| c == std::path::Component::ParentDir)
            || p.parent().is_none()
            || p.as_os_str().to_string_lossy().contains('=')
    }) {
        return Err(io::Error::other(
            "worktree path cannot be represented by rustc path mapping",
        ));
    }
    if roots.windows(2).any(|pair| pair[1].starts_with(&pair[0])) {
        return Err(io::Error::other(
            "overlapping roots cannot share source mappings",
        ));
    }
    Ok(())
}

fn read_maps(dir: &Path, root: &Path) -> Option<Vec<PathBuf>> {
    let data = fs::read_to_string(dir.join("roots")).ok()?;
    let paths: Vec<_> = env::split_paths(&data).collect();
    validate(&paths).ok()?;
    (paths.windows(2).all(|w| w[0] < w[1]) && paths.iter().any(|p| p == root)).then_some(paths)
}

impl Repo {
    pub(crate) fn frontend_store(&self) -> PathBuf {
        self.store.join("semantic")
    }
    // Only reuse maps published after Git discovery. Restrict this shortcut to
    // conventional checkout roots. Subdirectories and other layouts use Git.
    fn pinned(root: PathBuf, key: u64) -> Option<Self> {
        if env::vars_os().any(|(k, _)| k.to_string_lossy().starts_with("GIT_")) {
            return None;
        }
        let dot = root.join(".git");
        let kind = fs::symlink_metadata(&dot).ok()?.file_type();
        let common = if kind.is_dir() {
            dot
        } else if kind.is_file() {
            let pointer = fs::read_to_string(&dot).ok()?;
            let admin = native(pointer.trim_end().strip_prefix("gitdir: ")?);
            let worktrees = admin.parent()?;
            if !admin.is_absolute()
                || worktrees.file_name()? != "worktrees"
                || fs::read_to_string(admin.join("commondir")).ok()?.trim_end() != "../.."
                || native(fs::read_to_string(admin.join("gitdir")).ok()?.trim_end()) != dot
            {
                return None;
            }
            worktrees.parent()?.to_owned()
        } else {
            return None;
        };
        if !common.join("HEAD").is_file() || !common.join("objects").is_dir() {
            return None;
        }
        let store = common.join(VERSION);
        let roots = read_maps(&store.join(format!("maps-{key:016x}")), &root)?;
        Some(Self { root, store, roots })
    }

    pub fn discover() -> io::Result<Self> {
        Self::find(true)
    }

    pub fn inspect() -> io::Result<Self> {
        Self::find(false)
    }

    fn find(pin: bool) -> io::Result<Self> {
        if let Some(paths) = variable("SKYFORGE_COPIES") {
            // The explicit membership list is also the project key. No
            // registry, peer scanning, repository metadata or lock required.
            let mut roots: Vec<_> = env::split_paths(&paths).collect();
            roots.sort();
            roots.dedup();
            validate(&roots)?;
            let cwd = env::current_dir()?;
            let root = roots
                .iter()
                .find(|p| cwd.starts_with(p))
                .ok_or_else(|| io::Error::other("current directory is outside SKYFORGE_COPIES"))?
                .clone();
            let home = variable("CARGO_HOME")
                .map(PathBuf::from)
                .or_else(|| {
                    variable(if cfg!(windows) { "USERPROFILE" } else { "HOME" })
                        .map(|d| PathBuf::from(d).join(".cargo"))
                })
                .filter(|p| p.is_absolute())
                .ok_or_else(|| io::Error::other("expected absolute Cargo home"))?;
            let store = home
                .join(VERSION)
                .join(format!("copies-{:016x}", fingerprint(&roots)));
            return Ok(Self { root, store, roots });
        }
        let reserved = variable("SKYFORGE_WORKTREES");
        if pin {
            let cwd = env::current_dir()?;
            let key = fingerprint((&cwd, &reserved));
            if let Some(repo) = Self::pinned(cwd, key) {
                if variable("SKYFORGE_TRACE").is_some() {
                    eprintln!("skyforge: cached Git mapping");
                }
                return Ok(repo);
            }
        }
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
        // Cache only a mapping list, never a store path or rustc arguments.
        // New siblings cannot change an existing checkout's compiler flags.
        let key = fingerprint((&root, &reserved));
        let cohort = store.join(format!("maps-{key:016x}"));
        if pin {
            if let Some(roots) = read_maps(&cohort, &root) {
                return Ok(Self { root, store, roots });
            }
        }
        let list = git(&["worktree", "list", "--porcelain", "-z"])?;
        let mut roots: Vec<_> = list
            .split('\0')
            .filter_map(|s| s.strip_prefix("worktree "))
            .map(native)
            .collect();
        // Reserve stable agent directories before their Git worktrees exist.
        // Every participating process must see the same absolute paths.
        if let Some(reserved) = reserved {
            roots.extend(env::split_paths(&reserved));
        }
        // Preserve the order returned by a common sort even for paths
        // containing spaces. Never infer roots from arbitrary worktree files.
        if !roots.contains(&root) {
            roots.push(root.clone());
        }
        roots.sort();
        roots.dedup();
        validate(&roots)?;
        if pin {
            fs::create_dir_all(&store)?;
            if let Ok(stage) = staging(&cohort) {
                let data = env::join_paths(&roots).map_err(io::Error::other)?;
                let published = data.to_str().is_some_and(|s| {
                    fs::write(stage.join("roots"), s).is_ok() && fs::rename(&stage, &cohort).is_ok()
                });
                if !published {
                    let _ = fs::remove_dir_all(stage);
                    // Another process may have won publication.
                    if let Some(winner) = read_maps(&cohort, &root) {
                        roots = winner;
                    }
                }
            }
        }
        Ok(Self { root, store, roots })
    }

    pub fn configure(
        &self,
        cmd: &mut Command,
        args: &[OsString],
        map_deps: bool,
    ) -> io::Result<()> {
        if args
            .iter()
            .take_while(|s| *s != "--")
            .any(|s| s == "--target-dir" || s.to_string_lossy().starts_with("--target-dir="))
        {
            return Err(io::Error::other(
                "shared builds reserve their own target directory; omit --target-dir",
            ));
        }
        if crate::runtime::bundled() && env::var_os("SKYFORGE_SEMANTIC_DIR").is_none() {
            cmd.env("SKYFORGE_SEMANTIC_DIR", self.store.join("semantic"));
        }
        let maps = env::join_paths(&self.roots).map_err(io::Error::other)?;
        // Keep fingerprints for unremapped Cargo builds separate. Never write
        // binaries, build scripts or Cargo's target lock to a common directory.
        // Cargo doesn't fingerprint wrapper-added options. Use a different
        // target for every mapping policy and every ordered set of roots.
        let target = if map_deps {
            cmd.env(MAP_DEPS, "1");
            self.root
                .join(format!("target/skyforge-{:016x}", fingerprint(&self.roots)))
        } else {
            cmd.env_remove(MAP_DEPS);
            self.root.join("target/skyforge")
        };
        cmd.env("CARGO_TARGET_DIR", &target)
            .env("CARGO_BUILD_BUILD_DIR", target)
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
        let stats = crate::storage::measure(&self.store)?;
        println!(
            "store={}\nroots={} histories={} sessions={} objects={} bitcode={} logical_bytes={} unique_bytes={} allocated_bytes={} unique_objects={} latest_objects={} baseline_links={} unique_bitcode={} latest_bitcode={} baseline_bitcode_links={}",
            self.store.display(),
            self.roots.len(),
            stats.histories,
            stats.sessions,
            stats.objects,
            stats.bitcode,
            stats.logical, stats.unique, stats.allocated, stats.unique_objects, stats.latest_objects, stats.baseline_links,
            stats.unique_bitcode, stats.latest_bitcode, stats.baseline_bitcode_links
        );
        Ok(())
    }
}

pub fn enabled() -> bool {
    variable("SKYFORGE_SHARE").as_deref() == Some(OsStr::new("1"))
}

#[cfg(any(windows, target_os = "linux"))]
enum Prepared {
    // Drop the ordered root list in favor of rustc's cwd-only mapping.
    Root(usize),
    // Keep the root list. The workspace can include files above its cwd.
    Nested,
}

pub struct Plan {
    pub args: Vec<OsString>,
    #[cfg(any(windows, target_os = "linux"))]
    prepared: Option<Prepared>,
    #[cfg(any(windows, target_os = "linux"))]
    managed: Option<rolling::cache::Lease>,
    dir: PathBuf,
    baseline: PathBuf,
    idx: usize,
    publishing: bool,
    #[cfg(windows)]
    borrowed: Option<borrow::Borrow>,
    pub cold_key: u64,
}

/// The prepared driver executes multiple invocations. Keep publication
/// rights and any cache claim local to one request, never to the worker.
#[cfg(any(windows, target_os = "linux"))]
pub struct SessionHistory(Option<Plan>);

/// Only paths in a private, pinned session. The original plan holds the
/// collector lease until the compiler exits, even on a failed native link.
#[cfg(any(windows, target_os = "linux"))]
pub struct ColdBaseline {
    dir: PathBuf,
    base: PathBuf,
    key: u64,
}

#[cfg(any(windows, target_os = "linux"))]
impl ColdBaseline {
    /// Called only at the pinned rustc backend's post-finalization link
    /// boundary. No executable, ILK or Cargo fingerprint crosses it.
    pub fn publish(&self, incremental: Option<&Path>) -> Option<u64> {
        if incremental != Some(self.dir.as_path()) || self.base.exists() || !has_seed(&self.dir) {
            return None;
        }
        rolling::refresh(&self.base, &self.dir);
        self.base
            .symlink_metadata()
            .ok()?
            .is_dir()
            .then_some(self.key)
    }
}

#[cfg(any(windows, target_os = "linux"))]
impl SessionHistory {
    pub fn prepare(args: &[String]) -> io::Result<Option<Self>> {
        if variable("SKYFORGE_INTERNAL_SESSION_SHARE").as_deref() != Some(OsStr::new("1"))
            || variable("SKYFORGE_SESSION_DRIVER").as_deref() != Some(OsStr::new("1"))
        {
            return Ok(None);
        }
        let Some((compiler, flags)) = args.split_first() else {
            return Ok(None);
        };
        let expanded = crate::args::cargo_file(flags);
        let flags = expanded.as_deref().unwrap_or(flags);
        let flags: Vec<_> = flags.iter().map(OsString::from).collect();
        let Some(mut plan) = Plan::prepare(compiler.as_ref(), &flags)? else {
            return Ok(None);
        };
        plan.use_partition_driver();
        Ok(Some(Self(Some(plan))))
    }

    pub fn cold_key(&self) -> u64 {
        self.0.as_ref().unwrap().cold_key
    }

    /// Take a ticket before invoking rustc. Never publish a previous
    /// private session on a warm edit or after a failed seed operation.
    pub fn cold_baseline(&self) -> Option<ColdBaseline> {
        let plan = self.0.as_ref()?;
        if plan.cold_key == 0
            || !plan.baseline.ends_with("base-cwd-v1")
            || variable("SKYFORGE_EARLY_BASELINE").as_deref() != Some(OsStr::new("1"))
            || plan.dir.try_exists().ok()?
            || plan.baseline.try_exists().ok()?
        {
            return None;
        }
        Some(ColdBaseline {
            dir: plan.dir.clone(),
            base: plan.baseline.clone(),
            key: plan.cold_key,
        })
    }

    // Do the private fork only after scheduler admission. A competing
    // producer can have finished publishing while this compiler queued.
    pub fn admit(&mut self, compiler: &str) -> io::Result<(Vec<String>, bool)> {
        let plan = self.0.as_mut().unwrap();
        let mut args = Vec::with_capacity(plan.args.len() + 1);
        args.push(compiler.to_owned());
        let remap = match plan.admit(compiler.as_ref()) {
            Some(marker) if marker == "--skyforge-remap-cwd" => true,
            Some(_) => return Err(io::Error::other("unsupported session seed mode")),
            None => false,
        };
        for flag in plan.args.drain(..) {
            args.push(
                flag.into_string()
                    .map_err(|_| io::Error::other("non-Unicode session path"))?,
            );
        }
        if variable("SKYFORGE_TRACE").is_some() {
            eprintln!("skyforge: using prepared partition driver in shared session");
        }
        Ok((args, remap))
    }

    pub fn finish(mut self, success: bool) {
        self.0.take().unwrap().finish(success);
    }
}

#[cfg(any(windows, target_os = "linux"))]
impl Drop for SessionHistory {
    fn drop(&mut self) {
        if let Some(plan) = self.0.take() {
            plan.finish(false);
        }
    }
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

// The pilot opens its previous session in place. Don't send an existing
// junction (even an apparently warm private tree) to either compiler path.
// The driver subsequently pins the destination to close ordinary races.
#[cfg(windows)]
fn seed_path(path: &Path) -> bool {
    use std::os::windows::fs::MetadataExt;
    path.is_absolute()
        && path.ancestors().all(|dir| {
            if dir.file_name().is_none() {
                return dir.parent().is_none();
            }
            match dir.symlink_metadata() {
                Ok(m) => m.is_dir() && m.file_attributes() & 0x400 == 0,
                Err(e) => e.kind() == io::ErrorKind::NotFound,
            }
        })
}

// If the project already uses our exact remaps, leave those arguments
// untouched. A subset, a different order or any additional mapping may
// change the meaning of a path. Never merge two mapping policies.
fn apply_mappings(args: &mut Vec<OsString>, roots: &[PathBuf]) -> bool {
    let maps = roots.iter().map(|root| {
        let mut map = OsString::from("--remap-path-prefix=");
        map.push(root);
        map.push("=/skyforge/src");
        map
    });
    let mut configured = args
        .iter()
        .filter(|arg| arg.to_string_lossy().starts_with("--remap-path-prefix"))
        .peekable();
    if configured.peek().is_some() {
        return configured.map(OsString::as_os_str).eq(maps);
    }
    args.extend(maps);
    true
}

pub fn dependency_args(args: &[OsString]) -> Option<Vec<OsString>> {
    if variable(MAP_DEPS).as_deref() != Some(OsStr::new("1")) {
        return None;
    }
    let roots: Vec<_> = env::split_paths(&variable(MAPS)?).collect();
    let mut changed = args.to_owned();
    (apply_mappings(&mut changed, &roots) && changed.len() != args.len()).then_some(changed)
}

impl Plan {
    #[cfg(any(windows, target_os = "linux"))]
    pub fn use_partition_driver(&mut self) {
        let mapping = match self.prepared {
            Some(Prepared::Root(start)) => {
                let Ok(cwd) = env::current_dir() else { return };
                let map = OsString::from(format!(
                    "--remap-path-prefix={}=/skyforge/src",
                    cwd.display()
                ));
                if !self.args[start..].contains(&map) {
                    return;
                }
                Some((start, map))
            }
            Some(Prepared::Nested) => None,
            None => return,
        };
        let Some(unit) = self.dir.parent() else {
            return;
        };
        if let Some(limit) = rolling::cache::limit() {
            let private = self.dir.with_extension("managed-v1");
            let Ok(lease) = rolling::cache::Lease::claim(&private, limit) else {
                // A collector or an orphaned compiler may own this history.
                return;
            };
            self.managed = Some(lease);
        }
        self.baseline = unit.join("base-cwd-v1");
        self.dir.set_extension(if self.managed.is_some() {
            "managed-v1"
        } else {
            "cwd-v1"
        });
        self.cold_key = if self.dir.is_dir() || self.baseline.is_dir() {
            0
        } else {
            fingerprint(&self.baseline)
        };
        if let Some((start, map)) = mapping {
            self.args.truncate(start);
            self.args.push(map);
        }
    }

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
        if crate::build_script(args)
            || value(args, "--crate-type") == Some(OsStr::new("proc-macro"))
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
        let unit = if variable(MAP_DEPS).as_deref() == Some(OsStr::new("1")) {
            fingerprint((unit, "mapped-dependencies"))
        } else {
            unit
        };
        let mut changed = args.to_vec();
        // Absolute --out-dir can invalidate every CGU even when rustc
        // accepts the dep graph. Keep the exact same output location.
        let output = args
            .windows(2)
            .position(|p| p[0] == "--out-dir")
            .map(|i| i + 1);
        if let Some(i) = output {
            if let Ok(rel) = Path::new(&args[i]).strip_prefix(&cwd) {
                if !rel.as_os_str().is_empty()
                    && rel
                        .components()
                        .all(|c| matches!(c, std::path::Component::Normal(_)))
                {
                    changed[i] = rel.into();
                }
            }
        }
        #[cfg(any(windows, target_os = "linux"))]
        let prepared = if variable(MAP_DEPS).is_some()
            || args
                .iter()
                .any(|a| a.as_encoded_bytes().starts_with(b"--remap-path-prefix"))
        {
            None
        } else if cwd == repo.root {
            Some(Prepared::Root(changed.len()))
        } else if variable("SKYFORGE_INTERNAL_SESSION_SHARE").as_deref() == Some(OsStr::new("1"))
            && variable("SKYFORGE_SESSION_DRIVER").as_deref() == Some(OsStr::new("1"))
        {
            output.and_then(|i| {
                changed[i] = member::output(&repo.root, &cwd, &pkg, &args[i], &args[idx])?.into();
                Some(Prepared::Nested)
            })
        } else {
            None
        };
        #[cfg(any(windows, target_os = "linux"))]
        let unit = if matches!(prepared, Some(Prepared::Nested)) {
            fingerprint((
                unit,
                "nested-workspace-v1",
                cwd.strip_prefix(&repo.root).ok(),
                &repo.roots,
            ))
        } else {
            unit
        };
        if !apply_mappings(&mut changed, &repo.roots) {
            return Ok(None);
        }
        let unit = repo.store.join(format!("unit-{unit:016x}"));
        // Different Cargo target locks must not share writable bitcode.
        let owner = fingerprint((&repo.root, &args[idx]));
        let dir = unit.join(format!("tree-{owner:016x}"));
        let baseline = unit.join(format!("base-{:016x}", fingerprint(&repo.roots)));
        #[cfg(windows)]
        if (variable("SKYFORGE_DIRECT_SEED").as_deref() == Some(OsStr::new("1"))
            || variable("SKYFORGE_BORROW_METADATA").is_some())
            && (!seed_path(&dir) || !seed_path(&baseline))
        {
            return Ok(None);
        }
        let cold_key = if dir.is_dir() || baseline.is_dir() {
            0
        } else {
            fs::create_dir_all(&unit)?;
            fingerprint(&baseline)
        };
        Ok(Some(Self {
            args: changed,
            #[cfg(any(windows, target_os = "linux"))]
            prepared,
            #[cfg(any(windows, target_os = "linux"))]
            managed: None,
            dir,
            baseline,
            cold_key,
            idx,
            publishing: false,
            #[cfg(windows)]
            borrowed: None,
        }))
    }

    // The isolated driver can use an existing baseline as rustc's old
    // session, skipping the initial filesystem fork. The token names only
    // a sibling of this private unit, never a user-supplied source path.
    #[cfg(windows)]
    fn direct_seed(&self, compiler: &OsStr) -> Option<OsString> {
        if variable("SKYFORGE_DIRECT_SEED").as_deref() != Some(OsStr::new("1"))
            || env::var_os("SKYFORGE_SEMANTIC_DIR").is_some()
            || env::var_os("SKYFORGE_MSVC_INCREMENTAL").is_some()
            || env::current_exe()
                .ok()?
                .with_file_name("skyforge-rustc.exe")
                != Path::new(compiler)
            || !Path::new(compiler)
                .with_file_name("skyforge-seed-v1")
                .is_file()
            || !self.seed_layout()
        {
            return None;
        }
        let key = self.baseline.file_name()?.to_str()?.strip_prefix("base-")?;
        fs::create_dir(&self.dir).ok()?;
        Some(format!("--skyforge-seed={key}").into())
    }

    #[cfg(windows)]
    fn seed_layout(&self) -> bool {
        self.args.iter().any(|a| a == "--test")
            && self.args.iter().any(|a| a == "--emit=dep-info,link")
            && !self.args.iter().any(|a| {
                let a = a.to_string_lossy();
                let codegen = a.strip_prefix("-C").unwrap_or(&a);
                a.starts_with("--target")
                    || a.starts_with("-Z")
                    || (a.starts_with("--emit") && a != "--emit=dep-info,link")
                    || a == "-o"
                    || codegen.starts_with("save-temps")
                    || codegen.starts_with("linker")
                    || codegen.starts_with("lto")
            })
    }

    #[cfg(not(windows))]
    fn direct_seed(&self, _: &OsStr) -> Option<OsString> {
        None
    }

    #[cfg(windows)]
    fn stock_session(&self, compiler: &OsStr) -> bool {
        env::var_os("SKYFORGE_SEMANTIC_DIR").is_none()
            && env::var_os("SKYFORGE_MSVC_INCREMENTAL").is_none()
            && self.seed_layout()
            && borrow::supported(compiler)
    }

    #[cfg(windows)]
    fn thin_dir(&self) -> Option<PathBuf> {
        let count = borrow::units(&self.args)?;
        Some(
            self.dir
                .with_extension(format!("thin-20ddd0171-v1-{count}")),
        )
    }

    // An advisory scheduling key only. admit() still verifies the compiler,
    // the private lineage and all shared files after the broker grants it.
    pub fn setup_key(&self) -> Option<u64> {
        #[cfg(windows)]
        if self.cold_key == 0
            && variable("SKYFORGE_QUEUE_SEEDS").as_deref() == Some(OsStr::new("1"))
            && variable("SKYFORGE_BORROW_METADATA").as_deref() == Some(OsStr::new("thin"))
            && self.seed_layout()
            && !self.thin_dir()?.is_dir()
            && self.baseline.is_dir()
        {
            return Some(fingerprint(("thin-prepare-v1", &self.baseline)).max(1));
        }
        None
    }

    #[cfg(windows)]
    fn borrow_metadata(&mut self, compiler: &OsStr, thin: bool) -> Option<&'static str> {
        if !thin
            && (variable("SKYFORGE_BORROW_METADATA").as_deref() != Some(OsStr::new("1"))
                || borrow::units(&self.args).is_none()
                || !self.stock_session(compiler))
        {
            return None;
        }
        match borrow::Borrow::make(&self.baseline, &self.dir, thin) {
            Ok(guard) => {
                self.dir = guard.path().to_owned();
                self.borrowed = Some(guard);
                Some("borrowed")
            }
            Err(err) => {
                if variable("SKYFORGE_TRACE").is_some() {
                    eprintln!("skyforge: metadata borrowing unavailable ({err})");
                }
                // A redirect or a concurrent writer can be the reason.
                // Never retry an unchecked copy of that same candidate.
                Some("private")
            }
        }
    }

    #[cfg(not(windows))]
    fn borrow_metadata(&mut self, _: &OsStr, _: bool) -> Option<&'static str> {
        None
    }

    // Recheck after acquiring the lease. An earlier producer may just have
    // published. The compiler always writes to a private directory.
    pub fn admit(&mut self, compiler: &OsStr) -> Option<OsString> {
        let start = variable("SKYFORGE_TRACE").map(|_| std::time::Instant::now());
        #[cfg(any(windows, target_os = "linux"))]
        if self.baseline.ends_with("base-cwd-v1") {
            let source = rolling::seed(&self.baseline, &self.dir);
            self.args[self.idx] = {
                let mut path = OsString::from("incremental=");
                path.push(&self.dir);
                path
            };
            if start.is_some() {
                let state = if has_seed(&self.dir) {
                    "candidate"
                } else {
                    "cold"
                };
                eprintln!(
                    "skyforge: {state} {} source={source}{}",
                    self.dir.display(),
                    crate::trace_tag()
                );
            }
            return matches!(self.prepared, Some(Prepared::Root(_)))
                .then(|| "--skyforge-remap-cwd".into());
        }
        // Unlike temporary metadata links, green pre-LTO bitcode can
        // survive publication. Qualify *every* access, including warm
        // ones, before selecting this compiler-specific private tree.
        #[cfg(windows)]
        let thin = if variable("SKYFORGE_BORROW_METADATA").as_deref() == Some(OsStr::new("thin"))
            && self.stock_session(compiler)
        {
            let path = self.thin_dir()?;
            if !seed_path(&path) {
                return None;
            }
            self.dir = path;
            true
        } else {
            false
        };
        #[cfg(not(windows))]
        let thin = false;
        let mut seed = None;
        let mut source = "private";
        if !self.dir.is_dir() {
            if self.baseline.is_dir() {
                seed = self.direct_seed(compiler);
                if seed.is_some() {
                    source = "direct";
                } else if let Some(choice) = self.borrow_metadata(compiler, thin) {
                    source = choice;
                } else {
                    source = "baseline";
                    if let Err(e) = fork(&self.baseline, &self.dir, false) {
                        eprintln!("skyforge: seed unavailable ({e}), using private history");
                    }
                }
            } else if let Ok(stage) = staging(&self.baseline) {
                self.dir = stage;
                self.publishing = true;
                source = "producer";
            }
        }
        let mut incr = OsString::from("incremental=");
        incr.push(&self.dir);
        self.args[self.idx] = incr;
        if let Some(start) = start {
            #[cfg(windows)]
            if matches!(source, "baseline" | "borrowed") {
                let bytes = self.borrowed.as_ref().map_or(0, |borrow| borrow.bytes);
                eprintln!(
                    "skyforge: measurements seed_prepare_us={} metadata_borrowed_bytes={bytes}",
                    start.elapsed().as_micros()
                );
                if let Some(borrow) = &self.borrowed {
                    borrow.trace();
                }
            }
            #[cfg(not(windows))]
            let _ = start;
            let state = if seed.is_some() || has_seed(&self.dir) {
                "candidate"
            } else {
                "cold"
            };
            eprintln!(
                "skyforge: {state} {} source={source}{}",
                self.dir.display(),
                crate::trace_tag()
            );
        }
        seed
    }

    pub fn finish(&self, success: bool) {
        #[cfg(any(windows, target_os = "linux"))]
        if self.baseline.ends_with("base-cwd-v1") {
            if success {
                rolling::refresh(&self.baseline, &self.dir);
            }
            if let Some(lease) = &self.managed {
                lease.finish();
            }
            return;
        }
        #[cfg(windows)]
        if let Some(borrow) = &self.borrowed {
            if success {
                if let Err(err) = borrow.publish() {
                    eprintln!("skyforge: unable to publish private checkpoint ({err})");
                } else if variable("SKYFORGE_TRACE").is_some() {
                    eprintln!("skyforge: measurements private_checkpoint=1");
                }
            }
            return;
        }
        if !self.publishing {
            return;
        }
        if success && has_seed(&self.dir) {
            match fs::rename(&self.dir, &self.baseline) {
                Ok(()) => return,
                Err(e) if !self.baseline.is_dir() => eprintln!("skyforge: publication failed: {e}"),
                _ => {}
            }
        }
        let _ = fs::remove_dir_all(&self.dir);
    }
}

fn staging(dest: &Path) -> io::Result<PathBuf> {
    let stage = dest.with_extension(format!("{}-working", std::process::id()));
    fs::create_dir(&stage)?;
    Ok(stage)
}

// Older rustc versions pre-link the entire directory and overwrite .bc
// in place. Only the pinned rolling store can link bitcode and query data.
// Native objects are installed by unlink-and-replace (rustc_fs_util).
fn fork(base: &Path, dest: &Path, link_pinned: bool) -> io::Result<()> {
    let stage = staging(dest)?;
    let mut try_clone = true;
    let result = copy_snapshot(base, &stage, 0, link_pinned, &mut try_clone).and_then(|found| {
        if !found {
            return Err(io::Error::other("missing finalized session"));
        }
        fs::rename(&stage, dest)
    });
    if result.is_err() {
        let _ = fs::remove_dir_all(stage);
    }
    result
}

// Validate the seed during the one traversal that materializes it. No
// directory index to refresh and no second scan of the staged tree.
fn copy_snapshot(
    from: &Path,
    to: &Path,
    depth: usize,
    link_pinned: bool,
    clone: &mut bool,
) -> io::Result<bool> {
    let mut found = false;
    for item in fs::read_dir(from)? {
        let item = item?;
        let name = item.file_name();
        if depth == 0 && name == ".skyforge-input-v1" {
            continue;
        }
        let kind = item.file_type()?;
        let src = item.path();
        let dst = to.join(&name);
        if kind.is_dir() && depth < 2 {
            if name.to_string_lossy().ends_with("-working") {
                continue;
            }
            fs::create_dir(&dst)?;
            let finalized = depth == 0 || name.as_encoded_bytes().starts_with(b"s-");
            let child = copy_snapshot(&src, &dst, depth + 1, link_pinned && finalized, clone)?;
            found |= child && finalized;
        } else if kind.is_file() {
            found |= depth == 2 && name == "dep-graph.bin";
            if depth == 2
                && shareable(&src, &name, link_pinned)?
                && fs::hard_link(&src, &dst).is_ok()
            {
                continue;
            }
            copy_private(&src, &dst, clone)?;
        } else {
            return Err(io::Error::other("unexpected incremental entry"));
        }
    }
    Ok(found)
}

fn shareable(src: &Path, name: &OsStr, link_pinned: bool) -> io::Result<bool> {
    // rustc 1.100.1 reads the old graph and query cache by their old
    // paths. It writes a staging graph and a new query cache under a
    // different working directory. All scratch writers in our native
    // build require exclusive single-link access. Recheck both on upgrade.
    #[cfg(any(windows, target_os = "linux"))]
    if link_pinned && (name == "dep-graph.bin" || name == "query-cache.bin") {
        validate_pinned_frame(fs::File::open(src)?, name)?;
        return Ok(variable("SKYFORGE_LINK_METADATA").as_deref() != Some(OsStr::new("0")));
    }
    Ok(
        matches!(src.extension().and_then(OsStr::to_str), Some("o" | "obj"))
            || (link_pinned && name.as_encoded_bytes().ends_with(b".pre-lto.bc")),
    )
}

fn copy_private(src: &Path, dst: &Path, _clone: &mut bool) -> io::Result<()> {
    // A reflink has an independent inode, so rustc can overwrite its
    // pre-LTO bitcode without changing another checkout's session.
    #[cfg(all(
        target_os = "linux",
        any(target_arch = "x86_64", target_arch = "aarch64")
    ))]
    if *_clone {
        use std::os::fd::AsRawFd;
        use std::os::unix::fs::OpenOptionsExt;
        let input = fs::File::open(src)?;
        let mut output = fs::File::options()
            .write(true)
            .create_new(true)
            .mode(0o600)
            .open(dst)?;
        #[allow(unsafe_code)]
        fn clone_file(out: i32, source: i32) -> bool {
            unsafe extern "C" {
                fn ioctl(fd: i32, request: std::os::raw::c_ulong, ...) -> i32;
            }
            // SAFETY: FICLONE takes a source descriptor (not a pointer).
            // Both files are live, and the destination was just created.
            unsafe { ioctl(out, 0x4004_9409, source) == 0 }
        }
        if !clone_file(output.as_raw_fd(), input.as_raw_fd()) {
            // Probe at most once per fork on filesystems without reflinks.
            *_clone = false;
            io::copy(&mut &input, &mut output)?;
        }
        return Ok(());
    }
    fs::copy(src, dst).map(|_| ())
}

#[cfg(test)]
mod tests {
    use super::*;

    #[cfg(any(windows, target_os = "linux"))]
    #[test]
    fn nested_output_requires_a_plain_cargo_layout() {
        let root = env::temp_dir().join(format!("skyforge-member-{}", std::process::id()));
        fs::create_dir(&root).unwrap();
        let cwd = root.join("projects/rust");
        let pkg = cwd.join("crates/example");
        let leaf = root.join("target/skyforge/skyforge-session/s-0123456789abcdef0123456789abcdef");
        let deps = leaf.join("release/deps");
        let incr = deps.with_file_name("incremental");
        for dir in [&pkg, &deps, &incr] {
            fs::create_dir_all(dir).unwrap();
        }
        for dir in [&pkg, &cwd] {
            fs::write(dir.join("Cargo.toml"), b"").unwrap();
        }
        let resolve = |pkg: &Path, out: &Path, sibling: &Path| {
            let mut flag = OsString::from("incremental=");
            flag.push(sibling);
            member::output(&root, &cwd, pkg, out.as_os_str(), &flag)
        };
        assert_eq!(resolve(&pkg, &deps, &incr), None);
        fs::write(leaf.join(".skyforge-owner"), [1; 32]).unwrap();
        let relative = resolve(&pkg, &deps, &incr).unwrap();
        assert_eq!(
            relative,
            Path::new("../..").join(deps.strip_prefix(&root).unwrap())
        );
        assert_eq!(
            cwd.join(relative).canonicalize().unwrap(),
            deps.canonicalize().unwrap()
        );
        assert_eq!(resolve(&pkg, &deps, &root), None);
        assert_eq!(resolve(&pkg, &deps.with_file_name("examples"), &incr), None);
        let out = leaf.join("release/build/example-1/0123456789abcdef/out");
        fs::create_dir_all(&out).unwrap();
        assert_eq!(
            resolve(&pkg, &out, &incr),
            Some(Path::new("../..").join(out.strip_prefix(&root).unwrap()))
        );
        assert_eq!(
            resolve(&pkg, &out.with_file_name("fingerprint"), &incr),
            None
        );
        assert_eq!(
            resolve(&pkg, &out, &out.with_file_name("incremental")),
            None
        );
        let wrong = leaf.join("release/build/example-1/invalid/out");
        fs::create_dir_all(&wrong).unwrap();
        assert_eq!(resolve(&pkg, &wrong, &incr), None);
        let back = leaf.join("release/../release");
        assert_eq!(
            resolve(&pkg, &back.join("deps"), &back.join("incremental")),
            None
        );
        #[cfg(target_os = "linux")]
        {
            let alias = cwd.join("alias");
            std::os::unix::fs::symlink(&pkg, &alias).unwrap();
            assert_eq!(resolve(&alias, &deps, &incr), None);
            fs::remove_dir(&deps).unwrap();
            std::os::unix::fs::symlink(&incr, &deps).unwrap();
            assert_eq!(resolve(&pkg, &deps, &incr), None);
        }
        fs::remove_dir_all(root).unwrap();
    }

    #[test]
    fn preconfigured_roots_must_match_exactly() {
        let roots = [PathBuf::from("/one"), PathBuf::from("/two")];
        let mut flags = vec![OsString::from("--test")];
        assert!(apply_mappings(&mut flags, &roots));
        let original = flags.clone();
        assert!(apply_mappings(&mut flags, &roots));
        assert_eq!(flags, original);
        assert!(!apply_mappings(&mut flags, &roots[..1]));
        flags.swap(1, 2);
        assert!(!apply_mappings(&mut flags, &roots));
        flags.swap(1, 2);
        flags.pop();
        assert!(!apply_mappings(&mut flags, &roots));
        for flag in ["--remap-path-prefix", "--remap-path-prefix=/one=/elsewhere"] {
            assert!(!apply_mappings(&mut vec![OsString::from(flag)], &roots));
        }
    }

    #[test]
    fn competing_publications_cannot_mix_files() {
        let path = env::temp_dir().join(format!("skyforge-race-{}", std::process::id()));
        fs::create_dir(&path).unwrap();
        let baseline = path.join("base");
        let producers: Vec<_> = (0..4u8)
            .map(|n| {
                let dir = path.join(format!("{n}-working"));
                let session = dir.join("example/s-1-2-done");
                fs::create_dir_all(&session).unwrap();
                for name in ["dep-graph.bin", "part.pre-lto.bc", "part.o"] {
                    fs::write(session.join(name), [n]).unwrap();
                }
                Plan {
                    args: vec![],
                    #[cfg(any(windows, target_os = "linux"))]
                    prepared: None,
                    #[cfg(any(windows, target_os = "linux"))]
                    managed: None,
                    dir,
                    baseline: baseline.clone(),
                    idx: 0,
                    publishing: true,
                    #[cfg(windows)]
                    borrowed: None,
                    cold_key: 1,
                }
            })
            .collect();
        std::thread::scope(|s| {
            for plan in producers {
                s.spawn(move || plan.finish(true));
            }
        });
        assert_eq!(fs::read_dir(&path).unwrap().count(), 1);
        let private = path.join("tree");
        fork(&baseline, &private, false).unwrap();
        let session = private.join("example/s-1-2-done");
        let winner = fs::read(session.join("dep-graph.bin")).unwrap();
        for file in ["part.pre-lto.bc", "part.o"] {
            assert_eq!(fs::read(session.join(file)).unwrap(), winner);
        }
        fs::write(session.join("part.pre-lto.bc"), b"replaced").unwrap();
        assert_eq!(
            fs::read(baseline.join("example/s-1-2-done/part.pre-lto.bc")).unwrap(),
            winner
        );
        fs::remove_dir_all(path).unwrap();
    }
}
