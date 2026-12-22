//! Replay a narrow subset of *dirty* registry compilations. Cargo still
//! owns resolution, freshness and the output directory. Never import a
//! fingerprint or a writable file from a peer.
use crate::compiler::{
    BuildContext, CompileKind, CompileMode, DefaultExecutor, Executor, fingerprint,
};
use crate::workspace::{PackageId, Target};
use anyhow::{Context, Result, bail, ensure};
use blake3::{Hash, Hasher};
use cargo_util::ProcessBuilder;
use std::collections::BTreeSet;
use std::fs::{self, File};
use std::io::{self, Read, Write};
use std::path::{Component, Path, PathBuf};
use std::sync::OnceLock;
use std::sync::atomic::{AtomicUsize, Ordering::Relaxed};
use std::time::{Duration, Instant};
use tempfile::NamedTempFile;

#[path = "registry_codegen.rs"]
mod codegen;

const MIB: u64 = 1024 * 1024;
const MAX_ENTRY: u64 = 64 * MIB;
const BUDGET: u64 = 2 * 1024 * MIB;

pub(super) struct Cache {
    dir: PathBuf,
    sources: PathBuf,
    sysroot: PathBuf,
    version: String,
    compiler: OnceLock<Option<Hash>>,
    candidates: AtomicUsize,
    hits: AtomicUsize,
    stores: AtomicUsize,
    waits: AtomicUsize,
    codegen: codegen::Stats,
}

impl Cache {
    pub fn new(bcx: &BuildContext<'_, '_>) -> Self {
        let home = bcx.gctx.home().as_path_unlocked();
        Self {
            dir: home.join("skyforge/registry-v1"),
            sources: home.join("registry/src"),
            sysroot: bcx.target_data.info(CompileKind::Host).sysroot.clone(),
            version: bcx.rustc().verbose_version.clone(),
            compiler: OnceLock::new(),
            candidates: AtomicUsize::new(0),
            hits: AtomicUsize::new(0),
            stores: AtomicUsize::new(0),
            waits: AtomicUsize::new(0),
            codegen: codegen::Stats::default(),
        }
    }

    pub fn finish(&self) -> (usize, usize, usize, usize) {
        let stores = self.stores.swap(0, Relaxed);
        if stores != 0 {
            let _ = trim(&self.dir);
        }
        (
            self.candidates.swap(0, Relaxed),
            self.hits.swap(0, Relaxed),
            stores,
            self.waits.swap(0, Relaxed),
        )
    }

    pub fn exec(
        &self,
        cmd: &ProcessBuilder,
        id: PackageId,
        target: &Target,
        mode: CompileMode,
        stdout: &mut dyn FnMut(&str) -> Result<()>,
        stderr: &mut dyn FnMut(&str) -> Result<()>,
        request: &str,
    ) -> Result<()> {
        // Any unsupported or unreadable input takes the ordinary Cargo path.
        let entry = match self.entry(cmd, target) {
            Ok(entry) => entry,
            Err(reason) => {
                tracing::debug!(%id, %reason, "skipping registry lookup");
                return DefaultExecutor.exec(cmd, id, target, mode, stdout, stderr);
            }
        };
        self.candidates.fetch_add(1, Relaxed);
        // Reserve a cold producer before starting rustc or taking a scheduler
        // slot. Readers of published objects never compete for a reservation.
        let mut reservation = None;
        let restored = entry.restore().or_else(|_| {
            reservation = entry.reserve(&self.waits);
            entry.restore()
        });
        if let Ok(unused) = restored {
            // Cargo's JobState reports metadata-ready on successful completion.
            // Only expose the lint report after verifying all three artifacts.
            if !unused.is_empty() {
                stderr(&unused)?;
            }
            self.hits.fetch_add(1, Relaxed);
            return Ok(());
        }
        let mut compiler = cmd.clone();
        compiler.env(request, "record");
        let mut markers = 0;
        let mut printed = false;
        let mut diagnostic = false;
        let mut unused = None;
        DefaultExecutor.exec(
            &compiler,
            id,
            target,
            mode,
            &mut |line| {
                printed = true;
                stdout(line)
            },
            &mut |line| {
                if line == "skyforge: registry-v1 checked" {
                    markers += 1;
                    return Ok(());
                }
                match serde_json::from_str::<serde_json::Value>(line) {
                    Ok(m) if m["$message_type"] == "artifact" => {}
                    Ok(m) if m["$message_type"] == "unused_extern" && unused.is_none() => {
                        unused = Some(line.to_owned());
                    }
                    _ => diagnostic = true,
                }
                stderr(line)
            },
        )?;
        // Preserve diagnostics, and never publish across an input change.
        if markers == 1 && !printed && !diagnostic {
            let published = self.entry(cmd, target).and_then(|now| {
                ensure!(now.key == entry.key, "registry inputs changed");
                entry.publish(unused.as_deref().unwrap_or(""))
            });
            match published {
                Ok(()) => {
                    self.stores.fetch_add(1, Relaxed);
                }
                Err(reason) => tracing::debug!(%id, %reason, "skipping registry publication"),
            }
        } else {
            tracing::debug!(%id, markers, printed, diagnostic, "ineligible registry output");
        }
        Ok(())
    }

    fn entry(&self, cmd: &ProcessBuilder, target: &Target) -> Result<Entry> {
        for key in [
            "RUSTC_BOOTSTRAP",
            "RUSTC_LOG",
            "RUSTC_OVERRIDE_VERSION_STRING",
            "RUSTC_FORCE_UNSTABLE",
            "SKYFORGE_TRACE",
            "SKYFORGE_BACKEND_JOBS",
            "SKYFORGE_FUNCTIONS",
            "SKYFORGE_SEMANTIC_DIR",
        ] {
            ensure!(cmd.get_env(key).is_none());
        }
        let package = cmd.get_cwd().context("no registry directory")?;
        let relative = package.strip_prefix(&self.sources)?;
        ensure!(
            normal(relative, 2)
                && cmd.get_env("CARGO_MANIFEST_DIR").as_deref() == Some(package.as_os_str())
        );
        let source = target.src_path().path().context("no library source")?;
        ensure!(source.starts_with(package));
        let args: Vec<_> = cmd
            .get_args()
            .map(|s| s.to_str().context("non-Unicode argument"))
            .collect::<Result<_>>()?;
        let out = Path::new(
            args.windows(2)
                .find(|p| p[0] == "--out-dir")
                .context("no output")?[1],
        );
        let build = out.ancestors().nth(3).context("unsupported layout")?;
        let test_profile = build.ends_with("debug/build");
        ensure!((test_profile || build.ends_with("release/build")) && out.is_absolute());
        let unit = unit_dir(out, build)?;
        let mut key = Hasher::new_derive_key(if test_profile {
            "Skyforge registry debug v1"
        } else {
            "Skyforge registry v1"
        });
        let compiler = self
            .compiler
            .get_or_init(|| digest(Path::new(cmd.get_program())).ok())
            .context("unknown compiler")?;
        key.update(compiler.as_bytes());
        field(&mut key, self.version.as_bytes());
        field(&mut key, self.sysroot.as_os_str().as_encoded_bytes());
        if cfg!(target_vendor = "apple") {
            for name in [
                "MACOSX_DEPLOYMENT_TARGET",
                "IPHONEOS_DEPLOYMENT_TARGET",
                "TVOS_DEPLOYMENT_TARGET",
                "WATCHOS_DEPLOYMENT_TARGET",
                "XROS_DEPLOYMENT_TARGET",
                "SDKROOT",
            ] {
                if let Some(value) = cmd.get_env(name) {
                    field(&mut key, name.as_bytes());
                    field(&mut key, value.as_encoded_bytes());
                }
            }
        }
        field(&mut key, package.as_os_str().as_encoded_bytes());
        // Even without DWARF, rustc serializes source locations relative
        // to its physical working directory into crate metadata. The
        // lexical path alone does not catch a redirected registry root.
        let cwd = fs::canonicalize(package)?;
        field(&mut key, cwd.as_os_str().as_encoded_bytes());
        let version = cmd.get_env("CARGO_PKG_VERSION").context("no version")?;
        let version = version.to_str().context("non-Unicode version")?;
        field(&mut key, version.as_bytes());
        let mut deps = BTreeSet::new();
        let mut source_seen = false;
        let mut emitted = false;
        let mut embedded_debug = false;
        let mut suffix = None;
        let mut iter = args.into_iter();
        while let Some(arg) = iter.next() {
            field(&mut key, arg.as_bytes());
            let mut value = || iter.next().context("missing rustc argument");
            let input = match arg {
                "--out-dir" => {
                    ensure!(Path::new(value()?) == out);
                    unit
                }
                "--extern" => {
                    let (name, path) = value()?.split_once('=').context("extern without path")?;
                    let file = Path::new(path);
                    let dir = file.parent().context("no extern directory")?;
                    unit_dir(dir, build)?;
                    ensure!(file.extension().is_some_and(|s| s == "rmeta"));
                    deps.insert(file.to_path_buf());
                    field(&mut key, name.as_bytes());
                    file.strip_prefix(build)?
                        .to_str()
                        .context("invalid extern")?
                }
                "-L" => {
                    let search = value()?;
                    if let Some(native) = search.strip_prefix("native=") {
                        // Cargo passes -L native to downstream crates too.
                        // This path cannot locate Rust crates. Reject -l and
                        // require rustc to confirm no native library was used.
                        let name = unit_dir(Path::new(native), build)?;
                        field(&mut key, b"native");
                        field(&mut key, name.as_bytes());
                        continue;
                    }
                    let dir = Path::new(
                        search
                            .strip_prefix("dependency=")
                            .context("unknown search path")?,
                    );
                    let name = unit_dir(dir, build)?;
                    // An rlib may appear after metadata becomes available.
                    // Registry publication requires the driver to confirm
                    // that only rmeta was loaded outside the sysroot.
                    let mut meta = None;
                    let mut lib = None;
                    for entry in fs::read_dir(dir)? {
                        let path = entry?.path();
                        match path.extension().and_then(|s| s.to_str()) {
                            Some("rmeta") => ensure!(meta.replace(path).is_none()),
                            Some("rlib") => ensure!(lib.replace(path).is_none()),
                            Some("dll" | "dylib" | "so") => bail!("dynamic dependency"),
                            _ => {}
                        }
                    }
                    let meta = meta.context("missing metadata")?;
                    if let Some(lib) = lib {
                        ensure!(lib.file_stem() == meta.file_stem());
                    }
                    deps.insert(meta);
                    name
                }
                "-C" => {
                    let flag = value()?;
                    if let Some(hash) = flag.strip_prefix("extra-filename=-") {
                        ensure!(is_hash(hash) && suffix.replace(hash).is_none());
                    } else if matches!(flag, "debuginfo=1" | "debuginfo=2") {
                        // On the pinned x86-64 GNU/Linux target both limited
                        // and full DWARF live in the rlib. No split outputs
                        // or alternate targets are permitted by this parser.
                        ensure!(
                            cfg!(all(
                                target_os = "linux",
                                target_arch = "x86_64",
                                target_env = "gnu"
                            )) && self
                                .version
                                .lines()
                                .any(|line| line == "host: x86_64-unknown-linux-gnu")
                                && cmd
                                    .get_env("SKYFORGE_REGISTRY_DEBUG")
                                    .is_none_or(|v| v == "1")
                        );
                        ensure!(!embedded_debug);
                        embedded_debug = true;
                    } else {
                        ensure!(matches!(
                            flag.split_once('=').map(|p| p.0),
                            Some(
                                "opt-level"
                                    | "embed-bitcode"
                                    | "metadata"
                                    | "strip"
                                    | "codegen-units"
                                    | "panic"
                                    | "debug-assertions"
                                    | "overflow-checks"
                            )
                        ));
                    }
                    flag
                }
                "--crate-type" => {
                    let kind = value()?;
                    ensure!(matches!(kind, "lib" | "rlib"));
                    kind
                }
                "--crate-name" | "--cfg" | "--check-cfg" | "--cap-lints" | "--diagnostic-width" => {
                    value()?
                }
                "--emit=dep-info,metadata,link" => {
                    emitted = true;
                    continue;
                }
                "--error-format=json" | "--force-warn=unused_crate_dependencies" => continue,
                _ if arg.starts_with("--edition=") || arg.starts_with("--json=") => continue,
                _ if Path::new(arg) == source => {
                    source_seen = true;
                    continue;
                }
                _ => bail!("unsupported compiler option"),
            };
            field(&mut key, input.as_bytes());
        }
        // Accept debug/build only through the checked embedded DWARF
        // path. Other hosts and debug layouts keep Cargo's normal build.
        ensure!(source_seen && emitted && (!test_profile || embedded_debug));
        let name = format!(
            "{}-{}",
            target.crate_name(),
            suffix.context("no output hash")?
        );
        ensure!(normal(Path::new(&name), 1));
        // Directory membership also matters, e.g. a new competing mod.rs.
        field(&mut key, b"\0package");
        tree_digest(package, &mut key, MAX_ENTRY)?;
        field(&mut key, b"\0dependencies");
        for file in deps {
            field(
                &mut key,
                file.strip_prefix(build)?.as_os_str().as_encoded_bytes(),
            );
            key.update(digest(&file)?.as_bytes());
        }
        let key = key.finalize();
        Ok(Entry {
            key,
            blob: self.dir.join(key.to_hex().as_str()),
            package: package.to_owned(),
            source: source.to_owned(),
            version: version.to_owned(),
            outputs: [
                out.join(format!("{name}.d")),
                out.join(format!("lib{name}.rlib")),
                out.join(format!("lib{name}.rmeta")),
            ],
        })
    }
}

fn field(hash: &mut Hasher, bytes: &[u8]) {
    hash.update(&(bytes.len() as u64).to_le_bytes())
        .update(bytes);
}

fn normal(path: &Path, count: usize) -> bool {
    path.components().count() == count
        && path.components().all(|c| matches!(c, Component::Normal(_)))
}

fn is_hash(s: &str) -> bool {
    s.len() == 16 && s.bytes().all(|c| c.is_ascii_hexdigit())
}

fn unit_dir<'a>(dir: &'a Path, build: &Path) -> Result<&'a str> {
    let relative = dir.strip_prefix(build)?;
    ensure!(normal(relative, 3) && relative.ends_with("out"));
    ensure!(
        relative
            .parent()
            .and_then(Path::file_name)
            .and_then(|s| s.to_str())
            .is_some_and(is_hash)
    );
    relative.to_str().context("invalid unit directory")
}

fn digest(path: &Path) -> Result<Hash> {
    let meta = path.symlink_metadata()?;
    ensure!(meta.is_file() && meta.len() <= MAX_ENTRY);
    if path
        .extension()
        .is_some_and(|s| s == "rmeta" || s == "rlib")
    {
        ensure!(meta.len() > 0);
    }
    Ok(Hasher::new().update_reader(File::open(path)?)?.finalize())
}

fn tree_digest(root: &Path, key: &mut Hasher, limit: u64) -> Result<u64> {
    let mut bytes = 0;
    for (count, entry) in walkdir::WalkDir::new(root)
        .follow_root_links(false)
        .sort_by_file_name()
        .into_iter()
        .enumerate()
    {
        let entry = entry?;
        ensure!(count < 8192 && !entry.path_is_symlink());
        let meta = entry.metadata()?;
        #[cfg(windows)]
        {
            use std::os::windows::fs::MetadataExt;
            ensure!(meta.file_attributes() & 0x400 == 0);
        }
        // Include the root and all directories, even empty ones. On
        // Unix, include_str!("empty/../file") requires a searchable
        // 'empty' directory. Listing its contents only requires read
        // access. A failed path lookup must go back to the compiler.
        let path = entry.path();
        field(key, path.strip_prefix(root)?.as_os_str().as_encoded_bytes());
        if meta.is_dir() {
            #[cfg(unix)]
            ensure!(path.join(".").metadata()?.is_dir());
            key.update(b"d");
            continue;
        }
        ensure!(meta.is_file() && meta.len() <= limit - bytes);
        bytes += meta.len();
        key.update(b"f");
        key.update(digest(path)?.as_bytes());
    }
    Ok(bytes)
}

struct Entry {
    key: Hash,
    blob: PathBuf,
    package: PathBuf,
    source: PathBuf,
    version: String,
    outputs: [PathBuf; 3],
}

struct Reservation(PathBuf);

impl Drop for Reservation {
    fn drop(&mut self) {
        let _ = fs::remove_file(&self.0);
    }
}

impl Entry {
    fn reserve(&self, waits: &AtomicUsize) -> Option<Reservation> {
        let path = self.blob.with_extension("pending");
        fs::create_dir_all(path.parent()?).ok()?;
        match File::create_new(&path) {
            Ok(_) => return Some(Reservation(path)),
            Err(e) if e.kind() == io::ErrorKind::AlreadyExists => {}
            Err(_) => return None,
        }
        let start = Instant::now();
        let limit = Duration::from_secs(10);
        let age = path
            .symlink_metadata()
            .ok()?
            .modified()
            .ok()?
            .elapsed()
            .ok()?;
        if age < limit {
            waits.fetch_add(1, Relaxed);
            let mut delay = Duration::from_millis(2);
            while start.elapsed() < limit - age && path.exists() && !self.blob.exists() {
                std::thread::sleep(delay);
                delay = (delay * 2).min(Duration::from_millis(32));
            }
        }
        // A crash, timeout or non-reusable producer never prevents progress.
        None
    }

    // Store the common prerequisites and source stubs. Only the three rule
    // targets change per checkout. Never replace text in a source path.
    fn dependencies(&self) -> Result<String> {
        let dep = &self.outputs[0];
        let meta = dep.symlink_metadata()?;
        ensure!(meta.is_file() && meta.len() <= 4 * MIB);
        let parsed = fingerprint::parse_rustc_dep_info(dep)?;
        ensure!(parsed.files.contains_key(&self.source));
        for (name, value) in parsed.env {
            ensure!(name == "CARGO_PKG_VERSION" && value.as_deref() == Some(&self.version));
        }
        for path in parsed.files.keys() {
            let rel = path.strip_prefix(&self.package)?;
            // include_str!("../README.md") is often relative to src/.
            // The whole package tree was hashed with links disallowed.
            // Never let a path step outside it, even if it comes back in.
            let mut depth = 0;
            for component in rel.components() {
                match component {
                    Component::Normal(name)
                        if !cfg!(windows) || !name.as_encoded_bytes().contains(&b':') =>
                    {
                        depth += 1
                    }
                    Component::ParentDir if depth > 0 => depth -= 1,
                    _ => bail!("dep-info escapes the registry package"),
                }
            }
            ensure!(path.symlink_metadata()?.is_file());
        }
        let text = fs::read_to_string(dep)?;
        let mut parts = text.splitn(4, "\n\n");
        let mut rhs = None;
        for out in &self.outputs {
            let rule = parts.next().context("missing rule")?;
            let inputs = rule
                .strip_prefix(out.to_str().context("invalid output")?)
                .and_then(|s| s.strip_prefix(": "))
                .context("unexpected dep-info rule")?;
            ensure!(!inputs.contains(['\r', '\n']) && rhs.get_or_insert(inputs) == &inputs);
        }
        Ok(format!(
            "{}\n\n{}",
            rhs.unwrap(),
            parts.next().context("missing source list")?
        ))
    }

    // One atomically published file. The trailer covers the request key,
    // lengths and payload. Never use cached bytes as destination filenames.
    fn publish(&self, unused: &str) -> Result<()> {
        let deps = format!("{unused}\n{}", self.dependencies()?);
        ensure!(deps.len() as u64 <= 4 * MIB);
        let parent = self.blob.parent().unwrap();
        fs::create_dir_all(parent)?;
        let mut tmp = NamedTempFile::new_in(parent)?;
        let mut hash = Hasher::new();
        hash.update(self.key.as_bytes());
        let mut left = MAX_ENTRY;
        let mut input = deps.as_bytes();
        append(
            &mut input,
            deps.len() as u64,
            &mut tmp,
            &mut hash,
            &mut left,
        )?;
        for path in &self.outputs[1..] {
            let meta = path.symlink_metadata()?;
            ensure!(meta.is_file());
            append(
                &mut File::open(path)?,
                meta.len(),
                &mut tmp,
                &mut hash,
                &mut left,
            )?;
        }
        tmp.write_all(hash.finalize().as_bytes())?;
        tmp.persist(&self.blob)?;
        Ok(())
    }

    fn restore(&self) -> Result<String> {
        let meta = self.blob.symlink_metadata()?;
        ensure!(meta.is_file() && meta.len() <= MAX_ENTRY + 56);
        let mut data = File::open(&self.blob)?;
        let mut hash = Hasher::new();
        hash.update(self.key.as_bytes());
        let mut left = MAX_ENTRY;
        let n = length(&mut data, &mut hash, &mut left)?;
        ensure!(n <= 4 * MIB);
        let mut dep = vec![0; n as usize];
        data.read_exact(&mut dep)?;
        hash.update(&dep);
        let (unused, deps) = std::str::from_utf8(&dep)?
            .split_once('\n')
            .context("missing header")?;
        if !unused.is_empty() {
            let report: serde_json::Value = serde_json::from_str(unused)?;
            ensure!(
                report["$message_type"] == "unused_extern"
                    && report["unused_extern_names"].is_array()
            );
        }
        let (rules, files) = deps.split_once("\n\n").context("invalid dep-info")?;
        let dir = self.outputs[0].parent().unwrap();
        let mut staged = Vec::with_capacity(3);
        let mut tmp = NamedTempFile::new_in(dir)?;
        for output in &self.outputs {
            writeln!(tmp, "{}: {rules}\n", output.display())?;
        }
        tmp.write_all(files.as_bytes())?;
        staged.push(tmp);
        for _ in &self.outputs[1..] {
            let n = length(&mut data, &mut hash, &mut left)?;
            let mut tmp = NamedTempFile::new_in(dir)?;
            transfer(&mut data, n, &mut tmp, &mut hash)?;
            staged.push(tmp);
        }
        let mut checksum = [0; 32];
        data.read_exact(&mut checksum)?;
        ensure!(hash.finalize().as_bytes() == &checksum && data.read(&mut [0])? == 0);
        // The files get fresh mtimes. A later Cargo clean or rebuild can
        // freely overwrite them without mutating another checkout's cache.
        for (tmp, path) in staged.into_iter().zip(&self.outputs) {
            tmp.persist(path)?;
        }
        Ok(unused.to_owned())
    }
}

fn append(
    input: &mut impl Read,
    n: u64,
    out: &mut impl Write,
    hash: &mut Hasher,
    left: &mut u64,
) -> Result<()> {
    ensure!(n > 0 && n <= *left);
    *left -= n;
    hash.update(&n.to_le_bytes());
    out.write_all(&n.to_le_bytes())?;
    transfer(input, n, out, hash)
}

fn length(input: &mut impl Read, hash: &mut Hasher, left: &mut u64) -> Result<u64> {
    let mut buf = [0; 8];
    input.read_exact(&mut buf)?;
    hash.update(&buf);
    let n = u64::from_le_bytes(buf);
    ensure!(n > 0 && n <= *left);
    *left -= n;
    Ok(n)
}

fn transfer(
    input: &mut impl Read,
    mut n: u64,
    out: &mut impl Write,
    hash: &mut Hasher,
) -> Result<()> {
    let mut buf = [0; 64 * 1024];
    while n > 0 {
        let len = (n as usize).min(buf.len());
        input.read_exact(&mut buf[..len])?;
        hash.update(&buf[..len]);
        out.write_all(&buf[..len])?;
        n -= len as u64;
    }
    Ok(())
}

// The cache is expendable. A racing eviction simply produces a miss.
fn trim(dir: &Path) -> io::Result<()> {
    let mut size = 0u64;
    let mut files = Vec::new();
    for file in fs::read_dir(dir)?.flatten() {
        let Ok(meta) = file.metadata() else { continue };
        if !meta.is_file() {
            continue;
        }
        let name = file.file_name();
        let Some(name) = name.to_str() else { continue };
        let Ok(time) = meta.modified() else { continue };
        if name.len() == 64 && name.bytes().all(|c| c.is_ascii_hexdigit()) {
            files.push((time, meta.len(), file.path()));
            size = size.saturating_add(meta.len());
        } else if (name.starts_with(".tmp") || name.ends_with(".pending"))
            && time.elapsed().is_ok_and(|d| d.as_secs() > 86400)
        {
            let _ = fs::remove_file(file.path());
        }
    }
    if size > BUDGET {
        files.sort_unstable();
        for (_, bytes, path) in files {
            if size <= BUDGET * 3 / 4 {
                break;
            }
            if fs::remove_file(path).is_ok() {
                size -= bytes;
            }
        }
    }
    Ok(())
}
