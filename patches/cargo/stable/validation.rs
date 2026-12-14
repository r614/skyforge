//! Validity boundary for a fixed-command Cargo session. Capture Cargo's own
//! reads while it resolves the graph. Recheck the bytes, negative lookups and
//! target discovery inputs before reusing it. BuildRunner still owns source,
//! dep-info, generated-file, environment and build-script freshness.

use crate::compiler::{BuildContext, CompileKind};
use crate::workspace::SourceId;
use anyhow::{Context as _, Result, bail, ensure};
use cargo_util::paths;
use cargo_util_schemas::manifest::{TomlManifest, TomlTarget};
use std::collections::BTreeMap;
use std::ffi::OsString;
use std::io::{self, Read};
use std::path::{Path, PathBuf};
use std::sync::Mutex;
use std::{env, fs};

// Only one Cargo invocation runs at a time. The hooks below can be reached
// through different source loaders. Never hold this lock during a build.
static RECORDING: Mutex<Option<Result<Guard>>> = Mutex::new(None);

pub struct Start {
    recording: bool,
}

pub struct Guard {
    cwd: PathBuf,
    home: PathBuf,
    compiler: PathBuf,
    files: BTreeMap<PathBuf, Option<blake3::Hash>>,
    entries: BTreeMap<PathBuf, Kind>,
    directories: BTreeMap<PathBuf, Vec<(OsString, bool)>>,
    members: BTreeMap<PathBuf, Vec<(PathBuf, bool)>>,
}

impl Start {
    pub fn capture() -> Result<Self> {
        let cwd = env::current_dir()?;
        let home = crate::util::homedir(&cwd).context("missing Cargo home")?;
        let compiler = env::var_os("RUSTC").unwrap_or_else(|| "rustc".into());
        let mut guard = Guard {
            cwd: cwd.clone(),
            home: home.clone(),
            compiler: paths::resolve_executable(Path::new(&compiler))?,
            files: BTreeMap::new(),
            entries: BTreeMap::new(),
            directories: BTreeMap::new(),
            members: BTreeMap::new(),
        };
        for arg in env::args_os().skip(1).take_while(|arg| arg != "--") {
            let arg = arg.to_string_lossy();
            ensure!(
                !arg.starts_with("--config") && !arg.starts_with("-Z") && !arg.starts_with("-C"),
                "command-line configuration requires fresh resolution"
            );
        }
        for (name, _) in env::vars_os() {
            let name = name.to_string_lossy().to_ascii_uppercase();
            ensure!(
                !matches!(
                    name.as_str(),
                    "CARGO_PATHS" | "CARGO_REGISTRY_INDEX" | "RUST_TARGET_PATH"
                ) && !name.starts_with("CARGO_SOURCE_")
                    && !name.starts_with("CARGO_PATCH_"),
                "unsupported Cargo override {name}"
            );
        }
        // Check both paths including the missing one. Creating a config with
        // higher precedence can change flags or even redirect the build.
        for dir in cwd.ancestors().map(|p| p.join(".cargo")).chain([home]) {
            if kind(&dir)? == Kind::Directory {
                guard.entries.insert(dir.clone(), Kind::Directory);
            }
            for name in ["config", "config.toml"] {
                let path = dir.join(name);
                let bytes = read(&path)?;
                if let Some(contents) = &bytes {
                    let table: toml::Table = toml::from_str(std::str::from_utf8(contents)?)
                        .map_err(|_| anyhow::anyhow!("unrecognized Cargo config"))?;
                    for key in [
                        "include",
                        "source",
                        "paths",
                        "patch",
                        "registries",
                        "registry",
                    ] {
                        ensure!(!table.contains_key(key), "unsupported config key {key}");
                    }
                }
                guard.bytes(&path, bytes.as_deref())?;
            }
        }
        guard.ancestors(&cwd)?;
        let compiler = guard.compiler.clone();
        guard.file(&compiler)?;
        let mut active = RECORDING
            .lock()
            .map_err(|_| anyhow::anyhow!("invalid capture"))?;
        ensure!(active.is_none(), "nested graph capture");
        *active = Some(Ok(guard));
        Ok(Self { recording: true })
    }

    pub fn finish(mut self, bcx: &BuildContext<'_, '_>) -> Result<Guard> {
        let guard = RECORDING
            .lock()
            .map_err(|_| anyhow::anyhow!("invalid capture"))?
            .take()
            .context("missing graph capture")?;
        self.recording = false;
        let mut guard = guard?;
        ensure!(
            bcx.gctx.cwd() == guard.cwd && bcx.gctx.home().as_path_unlocked() == guard.home,
            "Cargo changed directories"
        );
        let rustc = bcx.rustc();
        // The launcher puts the selected sysroot/bin first. A project can
        // configure another command that forwards -vV to the same compiler.
        // Check the actual paths as well as the reported version.
        let rustc_on_path = paths::resolve_executable(Path::new("rustc"))?.canonicalize()?;
        let host = bcx.target_data.info(CompileKind::Host);
        let suffix = env::consts::EXE_SUFFIX;
        let stock = host.sysroot.join("bin").join(format!("rustc{suffix}"));
        let driver = env::current_exe()?.with_file_name(format!("skyforge-rustc{suffix}"));
        let compiler = guard.compiler.canonicalize()?;
        ensure!(
            (rustc.skyforge_sccache
                || rustc
                    .wrapper
                    .as_ref()
                    .is_none_or(|p| p.as_os_str().is_empty()))
                && rustc
                    .workspace_wrapper
                    .as_ref()
                    .is_none_or(|p| p.as_os_str().is_empty())
                && rustc_on_path == stock.canonicalize()?
                && paths::resolve_executable(&rustc.path)?.canonicalize()? == compiler
                && (compiler == rustc_on_path || compiler == driver.canonicalize()?)
                && rustc.commit_hash.as_deref() == Some("20ddd01716a87c0fcf06ae4752d85a4abc15bcdf"),
            "unsupported compiler or wrapper"
        );
        for &kind in &bcx.all_kinds {
            let info = bcx.target_data.get_info(kind).context("unknown target")?;
            ensure!(
                info.rustflags
                    .iter()
                    .chain(info.rustdocflags.iter())
                    .all(|f| {
                        !f.starts_with('@') && !f.starts_with("--sysroot") && !f.starts_with("-Z")
                    }),
                "external compiler configuration"
            );
        }
        let lock = bcx.ws.lock_root().join("Cargo.lock").into_path_unlocked();
        ensure!(guard.observed(&lock), "missing lockfile observation");
        ensure!(
            guard.observed(bcx.ws.root_manifest()),
            "missing root observation"
        );
        // create_bcx checks that each selected target is a file. An explicit
        // path can be outside every discovery directory. Cargo can also
        // canonicalize dep-info, so observing only the destination of a
        // symlink would miss a deleted or redirected source path.
        for unit in &bcx.roots {
            if let Some(path) = unit.target.src_path().path() {
                ensure!(
                    matches!(guard.entry(path.to_owned())?, Kind::File | Kind::Empty),
                    "missing target source"
                );
                for parent in path.ancestors().skip(1) {
                    if !guard.entries.contains_key(parent) {
                        guard.entry(parent.to_owned())?;
                    }
                }
            }
        }
        for pkg in bcx.ws.members().chain(bcx.packages.packages()) {
            ensure!(guard.observed(pkg.manifest_path()), "unobserved manifest");
        }
        for id in bcx.packages.package_ids() {
            ensure!(
                id.source_id().is_path() || id.source_id().is_crates_io(),
                "unsupported package source"
            );
        }
        // Reject inputs edited while Cargo was planning, before the first
        // build can create new filesystem entries.
        guard.check()?;
        Ok(guard)
    }
}

impl Drop for Start {
    fn drop(&mut self) {
        if self.recording {
            if let Ok(mut active) = RECORDING.lock() {
                *active = None;
            }
        }
    }
}

fn record(f: impl FnOnce(&mut Guard) -> Result<()>) {
    if let Ok(mut active) = RECORDING.lock()
        && let Some(Ok(guard)) = &mut *active
        && let Err(err) = f(guard)
    {
        *active = Some(Err(err));
    }
}

pub(crate) fn lockfile(path: &Path, contents: &str) {
    record(|guard| guard.bytes(path, Some(contents.as_bytes())));
}

pub(crate) fn index(path: &Path, read: &io::Result<Vec<u8>>) {
    record(|guard| match read {
        Ok(bytes) => guard.bytes(path, Some(bytes)),
        Err(err) if err.kind() == io::ErrorKind::NotFound => guard.bytes(path, None),
        Err(_) => bail!("unreadable index entry"),
    });
}

pub(crate) fn manifest(path: &Path, id: SourceId, contents: &str, toml: &TomlManifest) {
    record(|guard| {
        guard.bytes(path, Some(contents.as_bytes()))?;
        let root = path.parent().context("missing package root")?;
        if id.is_path() {
            guard.ancestors(root)?;
            if let Some(ws) = &toml.workspace {
                for pattern in ws.members.iter().chain(&ws.default_members).flatten() {
                    let pattern = root.join(pattern);
                    if pattern.to_string_lossy().contains(['*', '?', '[']) {
                        if !guard.members.contains_key(&pattern) {
                            let members = expand(&pattern)?;
                            guard.members.insert(pattern, members);
                        }
                    } else {
                        guard.entry(pattern)?;
                    }
                }
            }
        } else {
            ensure!(id.is_crates_io() && id.is_sparse(), "unsupported registry");
            let relative = root.strip_prefix(guard.home.join("registry/src"))?;
            let registry = relative.parent().context("missing registry name")?;
            let registry_home = guard.home.join("registry");
            guard.file(
                &registry_home
                    .join("index")
                    .join(registry)
                    .join("config.json"),
            )?;
            let ok = root.join(".cargo-ok");
            let marker = read(&ok)?.context("incomplete registry package")?;
            ensure!(
                serde_json::from_slice::<serde_json::Value>(&marker)?["v"] == 1,
                "invalid registry completion marker"
            );
            guard.bytes(&ok, Some(&marker))?;
            // A nonempty archive and a valid completion marker are Cargo's
            // prerequisites for reusing an already unpacked package.
            let mut archive = registry_home.join("cache").join(relative).into_os_string();
            archive.push(".crate");
            ensure!(
                guard.entry(PathBuf::from(archive))? == Kind::File,
                "missing registry archive"
            );
        }
        if let Some(package) = toml.package() {
            if package.build.is_none() {
                guard.entry(root.join("build.rs"))?;
            }
            if package.readme.is_none() {
                for name in ["README.md", "README.txt", "README"] {
                    guard.entry(root.join(name))?;
                }
            }
            // Fully normalized published manifests turn off discovery. Do
            // not walk their source trees. Older manifests with omitted
            // paths can also consult legacy src/<name>.rs candidates.
            let lib = toml.lib.as_slice();
            let bins = toml.bin.as_deref().unwrap_or_default();
            let benches = toml.bench.as_deref().unwrap_or_default();
            if lib
                .iter()
                .chain(bins)
                .chain(benches)
                .any(|t| t.path.is_none())
            {
                guard.directory(root.join("src"))?;
            } else {
                if discover(package.autolib, lib) {
                    guard.entry(root.join("src/lib.rs"))?;
                }
                if discover(package.autobins, bins) {
                    guard.entry(root.join("src/main.rs"))?;
                }
            }
            for (dir, auto, targets) in [
                ("src/bin", package.autobins, bins),
                ("benches", package.autobenches, benches),
                (
                    "examples",
                    package.autoexamples,
                    toml.example.as_deref().unwrap_or_default(),
                ),
                (
                    "tests",
                    package.autotests,
                    toml.test.as_deref().unwrap_or_default(),
                ),
            ] {
                if discover(auto, targets) {
                    guard.directory(root.join(dir))?;
                }
            }
        }
        Ok(())
    });
}

// Mirrors workspace/parser/targets.rs::are_normalized_ on the pinned Cargo.
fn discover(auto: Option<bool>, targets: &[TomlTarget]) -> bool {
    auto != Some(false) || targets.iter().any(|t| t.name.is_none() || t.path.is_none())
}

impl Guard {
    fn ancestors(&mut self, root: &Path) -> Result<()> {
        for dir in root.ancestors() {
            if !self.entries.contains_key(dir) {
                self.entry(dir.to_owned())?;
            }
            // A new ancestor manifest can change workspace membership.
            self.file(&dir.join("Cargo.toml"))?;
        }
        Ok(())
    }

    fn file(&mut self, path: &Path) -> Result<()> {
        if !self.files.contains_key(path) {
            self.bytes(path, read(path)?.as_deref())?;
        }
        Ok(())
    }

    fn bytes(&mut self, path: &Path, bytes: Option<&[u8]>) -> Result<()> {
        let hash = bytes.map(blake3::hash);
        if let Some(old) = self.files.insert(path.to_owned(), hash) {
            ensure!(hash == old, "changed during graph capture");
        }
        Ok(())
    }

    fn observed(&self, path: &Path) -> bool {
        self.files.get(path).is_some_and(Option::is_some)
    }

    fn entry(&mut self, path: PathBuf) -> Result<Kind> {
        let kind = kind(&path)?;
        if let Some(old) = self.entries.insert(path, kind) {
            ensure!(kind == old, "changed entry during capture");
        }
        Ok(kind)
    }

    fn directory(&mut self, dir: PathBuf) -> Result<()> {
        if self.directories.contains_key(&dir) {
            return Ok(());
        }
        let names = listing(&dir)?;
        for (name, is_dir) in &names {
            if *is_dir {
                self.entry(dir.join(name).join("main.rs"))?;
            }
        }
        self.directories.insert(dir, names);
        Ok(())
    }

    pub fn check(&self) -> Result<()> {
        ensure!(self.cwd == env::current_dir()?, "session moved");
        let compiler = env::var_os("RUSTC").unwrap_or_else(|| "rustc".into());
        ensure!(
            paths::resolve_executable(Path::new(&compiler))? == self.compiler,
            "compiler selection changed"
        );
        for (path, hash) in &self.files {
            ensure!(
                read(path)?.as_deref().map(blake3::hash) == *hash,
                "changed graph input {}",
                path.display()
            );
        }
        for (path, expected) in &self.entries {
            ensure!(kind(path)? == *expected, "changed entry {}", path.display());
        }
        for (path, entries) in &self.directories {
            ensure!(
                listing(path)? == *entries,
                "changed target directory {}",
                path.display()
            );
        }
        for (pattern, entries) in &self.members {
            ensure!(
                expand(pattern)? == *entries,
                "changed membership {}",
                pattern.display()
            );
        }
        Ok(())
    }
}

#[derive(Clone, Copy, Eq, PartialEq)]
enum Kind {
    Missing,
    File,
    Empty,
    Directory,
}

fn kind(path: &Path) -> Result<Kind> {
    let meta = match fs::symlink_metadata(path) {
        Ok(meta) => meta,
        Err(err) if err.kind() == io::ErrorKind::NotFound => return Ok(Kind::Missing),
        Err(err) => return Err(err.into()),
    };
    #[cfg(windows)]
    {
        use std::os::windows::fs::MetadataExt;
        ensure!(
            meta.file_attributes() & 0x400 == 0,
            "reparse point {}",
            path.display()
        );
    }
    if meta.is_file() {
        Ok(if meta.len() == 0 {
            Kind::Empty
        } else {
            Kind::File
        })
    } else if meta.is_dir() {
        Ok(Kind::Directory)
    } else {
        bail!("unsupported file type {}", path.display())
    }
}

fn read(path: &Path) -> Result<Option<Vec<u8>>> {
    const LIMIT: u64 = 16 * 1024 * 1024;
    match kind(path)? {
        Kind::Missing => return Ok(None),
        Kind::Directory => bail!("unexpected directory {}", path.display()),
        _ => {}
    }
    let mut bytes = Vec::new();
    fs::File::open(path)?
        .take(LIMIT + 1)
        .read_to_end(&mut bytes)?;
    ensure!(bytes.len() as u64 <= LIMIT, "graph input too large");
    Ok(Some(bytes))
}

fn listing(path: &Path) -> Result<Vec<(OsString, bool)>> {
    if kind(path)? != Kind::Directory {
        return Ok(Vec::new());
    }
    let mut names = Vec::new();
    for entry in fs::read_dir(path)? {
        let entry = entry?;
        let ty = entry.file_type()?;
        ensure!(ty.is_file() || ty.is_dir(), "unsupported target entry");
        names.push((entry.file_name(), ty.is_dir()));
    }
    names.sort_unstable();
    Ok(names)
}

fn expand(pattern: &Path) -> Result<Vec<(PathBuf, bool)>> {
    let pattern = pattern.to_str().context("non-Unicode workspace glob")?;
    ensure!(!pattern.contains("**"), "recursive workspace glob");
    let mut members = Vec::new();
    for path in glob::glob(pattern)? {
        let path = path?;
        // Cargo's fallback for no matches differs from matching only files.
        let is_dir = kind(&path)? == Kind::Directory;
        members.push((path, is_dir));
    }
    members.sort_unstable();
    Ok(members)
}
