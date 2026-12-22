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

#[path = "validation_batch.rs"]
mod batch;

// Only one Cargo invocation runs at a time. The hooks below can be reached
// through different source loaders. Never hold this lock during a build.
static RECORDING: Mutex<Option<Result<Guard>>> = Mutex::new(None);

pub struct Start {
    recording: bool,
}

#[derive(Default)]
pub struct Checks {
    pub leader: bool,
    pub peer: bool,
    pub driver: bool,
}

pub struct Guard {
    cwd: PathBuf,
    home: PathBuf,
    compiler: PathBuf,
    pinned: Option<batch::Pinned>,
    streamed_compiler: Option<blake3::Hash>,
    inputs: Inputs,
    shared: Option<batch::Registry>,
    directories: BTreeMap<PathBuf, Vec<(OsString, bool)>>,
    members: BTreeMap<PathBuf, Vec<(PathBuf, bool)>>,
}

#[derive(Default)]
struct Inputs {
    files: BTreeMap<PathBuf, Option<blake3::Hash>>,
    entries: BTreeMap<PathBuf, Kind>,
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
            pinned: None,
            streamed_compiler: None,
            inputs: Inputs::default(),
            shared: None,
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
                guard.inputs.entries.insert(dir.clone(), Kind::Directory);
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
        // A short-lived detached host owns the sibling driver. Only hold
        // that exact executable. Never pin project files, a configured
        // wrapper or the user's rustc. Recheck the path on every request.
        if cfg!(windows)
            && env::var_os("SKYFORGE_INTERNAL_READY").is_some()
            && env::var_os("SKYFORGE_SESSION_DRIVER").as_deref() == Some("1".as_ref())
            && env::var_os("SKYFORGE_PIN_DRIVER").as_deref() != Some("0".as_ref())
            && guard.compiler == env::current_exe()?.with_file_name("skyforge-rustc.exe")
        {
            guard.pinned = batch::Pinned::capture(&guard.compiler);
        }
        if guard.pinned.is_some() {
            if env::var_os("SKYFORGE_SESSION_TRACE").is_some() {
                eprintln!("skyforge: pinned session driver");
            }
        } else if env::var_os("SKYFORGE_STREAM_DRIVER")
            .map_or(cfg!(target_os = "linux"), |mode| mode == "1")
        {
            // The executable dwarfs the manifests. On Linux the reusable
            // validation buffer can leave a driver-sized allocation in
            // each Cargo host. Stream the same bytes on every check.
            guard.streamed_compiler = Some(hash_compiler(&guard.compiler)?);
        } else {
            let compiler = guard.compiler.clone();
            guard.file(&compiler)?;
        }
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
                    if !guard.inputs.entries.contains_key(parent) {
                        guard.entry(parent.to_owned())?;
                    }
                }
            }
        }
        let registry = guard.home.join("registry");
        let mut overlaps = guard.cwd.starts_with(&registry)
            || lock.starts_with(&registry)
            || guard.compiler.starts_with(&registry);
        for pkg in bcx.ws.members().chain(bcx.packages.packages()) {
            ensure!(guard.observed(pkg.manifest_path()), "unobserved manifest");
            overlaps |= pkg.package_id().source_id().is_path()
                && pkg.manifest_path().starts_with(&registry);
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
        let minimum = match env::var_os("SKYFORGE_BATCH_VALIDATION") {
            Some(v) if v == "1" => Some(1),
            None if cfg!(all(windows, target_env = "msvc", target_arch = "x86_64")) => Some(256),
            _ => None,
        };
        if !overlaps && let Some(minimum) = minimum {
            // Only the launcher-selected sibling driver is eligible. The
            // selected toolchain, workspace and compiler path are still
            // checked independently in every process.
            let shared_driver = guard.streamed_compiler.filter(|_| {
                guard.compiler == driver
                    && env::var_os("SKYFORGE_SESSION_DRIVER").as_deref() == Some("1".as_ref())
                    && env::var_os("SKYFORGE_BATCH_DRIVER").as_deref() == Some("1".as_ref())
            });
            guard.shared = batch::Registry::extract(
                &guard.home,
                &mut guard.inputs,
                minimum,
                shared_driver.map(|expected| (guard.compiler.as_path(), expected)),
            );
        }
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

// Cargo can accept relocated fingerprints. The suffix in a live Workspace
// is only valid for the checkout that claimed it, even when no manifest
// changed. Re-enter shared_output on clean, replacement or redirection.
pub(super) fn shared_target(dir: &Path, owner: &Path, key: &[u8; 32]) {
    record(|guard| {
        ensure!(
            guard.entry(dir.to_owned())? == Kind::Directory,
            "missing shared target directory"
        );
        guard.bytes(owner, Some(key))
    });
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
            if !self.inputs.entries.contains_key(dir) {
                self.entry(dir.to_owned())?;
            }
            // A new ancestor manifest can change workspace membership.
            self.file(&dir.join("Cargo.toml"))?;
        }
        Ok(())
    }

    fn file(&mut self, path: &Path) -> Result<()> {
        if !self.inputs.files.contains_key(path) {
            self.bytes(path, read(path)?.as_deref())?;
        }
        Ok(())
    }

    fn bytes(&mut self, path: &Path, bytes: Option<&[u8]>) -> Result<()> {
        let hash = bytes.map(blake3::hash);
        if let Some(old) = self.inputs.files.insert(path.to_owned(), hash) {
            ensure!(hash == old, "changed during graph capture");
        }
        Ok(())
    }

    fn observed(&self, path: &Path) -> bool {
        self.inputs.files.get(path).is_some_and(Option::is_some)
    }

    fn entry(&mut self, path: PathBuf) -> Result<Kind> {
        let kind = kind(&path)?;
        if let Some(old) = self.inputs.entries.insert(path, kind) {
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

    pub fn check(&self) -> Result<Checks> {
        ensure!(self.cwd == env::current_dir()?, "session moved");
        let compiler = env::var_os("RUSTC").unwrap_or_else(|| "rustc".into());
        ensure!(
            paths::resolve_executable(Path::new(&compiler))? == self.compiler,
            "compiler selection changed"
        );
        if let Some(pin) = &self.pinned {
            ensure!(pin.matches(&self.compiler), "pinned compiler changed");
        }
        let checks = match &self.shared {
            Some(registry) => registry.check()?,
            None => Checks::default(),
        };
        if !checks.driver
            && let Some(expected) = self.streamed_compiler
        {
            ensure!(
                hash_compiler(&self.compiler)? == expected,
                "compiler contents changed"
            );
        }
        self.inputs.check()?;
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
        Ok(checks)
    }
}

impl Inputs {
    fn check(&self) -> Result<()> {
        let mut scratch = Vec::new();
        for (path, hash) in &self.files {
            let unchanged = match hash {
                Some(expected) => read_into(path, &mut scratch)?
                    .is_some_and(|bytes| blake3::hash(bytes) == *expected),
                None => kind(path)? == Kind::Missing,
            };
            ensure!(unchanged, "changed graph input {}", path.display());
        }
        drop(scratch);
        for (path, expected) in &self.entries {
            ensure!(kind(path)? == *expected, "changed entry {}", path.display());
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

fn metadata(path: &Path) -> io::Result<Option<fs::Metadata>> {
    match fs::symlink_metadata(path) {
        Ok(meta) => Ok(Some(meta)),
        Err(err) if err.kind() == io::ErrorKind::NotFound => Ok(None),
        Err(err) => Err(err),
    }
}

fn kind(path: &Path) -> Result<Kind> {
    match metadata(path)? {
        Some(meta) => classify(path, &meta),
        None => Ok(Kind::Missing),
    }
}

fn classify(path: &Path, meta: &fs::Metadata) -> Result<Kind> {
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
    let mut bytes = Vec::new();
    let present = read_into(path, &mut bytes)?.is_some();
    Ok(present.then_some(bytes))
}

fn open_input(path: &Path) -> Result<Option<(fs::File, u64)>> {
    #[cfg(windows)]
    let (file, meta) = {
        use std::os::windows::fs::OpenOptionsExt;
        // Inspect the same handle we read, without following a final reparse point.
        const FILE_FLAG_OPEN_REPARSE_POINT: u32 = 0x0020_0000;
        let mut options = fs::File::options();
        options
            .read(true)
            .custom_flags(FILE_FLAG_OPEN_REPARSE_POINT);
        let file = match options.open(path) {
            Ok(file) => file,
            Err(err) if err.kind() == io::ErrorKind::NotFound && metadata(path)?.is_none() => {
                return Ok(None);
            }
            Err(err) => return Err(err.into()),
        };
        let meta = file.metadata()?;
        (file, meta)
    };
    #[cfg(not(windows))]
    let Some(meta) = metadata(path)? else {
        return Ok(None);
    };
    ensure!(
        classify(path, &meta)? != Kind::Directory,
        "unexpected directory {}",
        path.display()
    );
    #[cfg(not(windows))]
    let file = fs::File::open(path)?;
    Ok(Some((file, meta.len())))
}

// Read the actual executable on every validation. The compiler can be
// much larger than the manifests and index files that need parsing.
// The stream is bounded even when its length changes under us.
fn hash_compiler(path: &Path) -> Result<blake3::Hash> {
    let (file, _) = open_input(path)?.context("missing compiler")?;
    compiler_digest(&file)
}

fn compiler_digest(file: &fs::File) -> Result<blake3::Hash> {
    const LIMIT: u64 = 128 * 1024 * 1024;
    let mut hash = blake3::Hasher::new();
    hash.update_reader(file.take(LIMIT + 1))?;
    ensure!(hash.count() <= LIMIT, "compiler too large");
    Ok(hash.finalize())
}

fn read_into<'a>(path: &Path, bytes: &'a mut Vec<u8>) -> Result<Option<&'a [u8]>> {
    const LIMIT: u64 = 16 * 1024 * 1024;
    let Some((file, len)) = open_input(path)? else {
        return Ok(None);
    };
    // Size is only a hint. Leave space for the EOF probe and check the actual
    // bytes read even if the file grows between opening and reading.
    bytes.clear();
    bytes.reserve_exact(len.min(LIMIT) as usize + 1);
    file.take(LIMIT + 1).read_to_end(bytes)?;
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
