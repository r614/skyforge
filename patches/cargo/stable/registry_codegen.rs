//! A stable rustc output path for registry libraries which can run macros.
//! Every invocation still runs the compiler in the original directory.
//! A successful session moves from ready -> working/next -> ready. Only
//! the owner of the scratch directory can touch a mutable session.
use super::*;
use same_file::Handle;
use std::collections::HashSet;

#[path = "../../../driver/src/registry_stage.rs"]
mod stage;

// Match Cargo's parser even if the rest of the message is too deeply
// nested to represent as a serde_json::Value.
#[derive(serde::Deserialize)]
struct ArtifactNotification {
    artifact: String,
}

#[derive(Default)]
pub struct Stats {
    runs: AtomicUsize,
    loaded: AtomicUsize,
    stored: AtomicUsize,
    busy: AtomicUsize,
    objects: AtomicUsize,
    reused: AtomicUsize,
}

struct Stage {
    work: PathBuf,
    owner: Option<(File, PathBuf)>,
    private: PathBuf,
    names: [String; 3],
    key: Hash,
    previous: HashSet<Handle>,
}

impl Drop for Stage {
    fn drop(&mut self) {
        // Never leave partial or unattested compiler state in ready.
        self.previous.clear();
        if let Some((file, path)) = self.owner.as_ref() {
            // A pipe error or unwinding can leave a compiler running.
            // Abandon the reservation for recovery if it still has a reader.
            if file.unlock().is_err() || file.try_lock().is_err() || !path.exists() {
                return;
            }
        }
        let _ = fs::remove_dir_all(&self.work);
    }
}

impl Cache {
    pub fn finish_codegen(&self) -> [usize; 6] {
        let c = &self.codegen;
        let counts = [
            &c.runs, &c.loaded, &c.stored, &c.busy, &c.objects, &c.reused,
        ]
        .map(|n| n.swap(0, Relaxed));
        if counts[2] != 0 {
            let _ = prune(&self.dir.with_file_name("cgu-v1"));
        }
        counts
    }

    pub fn incremental(
        &self,
        cmd: &ProcessBuilder,
        id: PackageId,
        target: &Target,
        mode: CompileMode,
        stdout: &mut dyn FnMut(&str) -> Result<()>,
        stderr: &mut dyn FnMut(&str) -> Result<()>,
        request: &str,
        trace: bool,
    ) -> Result<()> {
        let mut stage = match self.stage(cmd, target, trace) {
            Ok(stage) => stage,
            Err(reason) => {
                tracing::debug!(%id, %reason, "skipping registry codegen");
                return DefaultExecutor.exec(cmd, id, target, mode, stdout, stderr);
            }
        };
        let mut compiler = cmd.clone();
        let (_, owner) = stage.owner.as_ref().context("no registry reservation")?;
        compiler.env(request, format!("cgu:{}", owner.display()));
        self.codegen.runs.fetch_add(1, Relaxed);
        let mut copied = [false; 3];
        DefaultExecutor.exec(&compiler, id, target, mode, stdout, &mut |line| {
            if let Ok(ArtifactNotification { artifact: path }) = serde_json::from_str(line) {
                let Some(i) = stage
                    .names
                    .iter()
                    .position(|n| stage.work.join("out").join(n) == Path::new(&path))
                else {
                    ensure!(
                        !path.ends_with(".rmeta"),
                        "unexpected metadata notification"
                    );
                    return stderr(line);
                };
                let mut message: serde_json::Value = serde_json::from_str(line)?;
                ensure!(
                    message["$message_type"] == "artifact" && !copied[i],
                    "invalid compiler artifact notification"
                );
                // Cargo can immediately start downstream tasks on a metadata
                // notification. Install a private inode before forwarding it.
                stage.install(i)?;
                copied[i] = true;
                message["artifact"] = serde_json::Value::String(
                    stage
                        .private
                        .join(&stage.names[i])
                        .to_string_lossy()
                        .into_owned(),
                );
                return stderr(&message.to_string());
            }
            stderr(line)
        })?;
        for (i, done) in copied.into_iter().enumerate() {
            if !done {
                stage.install(i)?;
            }
        }
        if let Err(reason) = stage.commit(&self.codegen, trace) {
            tracing::debug!(%id, %reason, "discarding registry codegen session");
        }
        Ok(())
    }

    fn stage(&self, cmd: &ProcessBuilder, target: &Target, trace: bool) -> Result<Stage> {
        // ProcessBuilder's override map is case-sensitive even on Windows,
        // while the final child environment folds the names. Defer ambiguous
        // commands to Cargo before reserving a stage or running any macro.
        if cfg!(windows) {
            ensure!(!cmd.get_envs().keys().any(|key| {
                [
                    "SKYFORGE_REGISTRY_CGU",
                    "CARGO_MANIFEST_DIR",
                    "RUSTC_BOOTSTRAP",
                    "SKYFORGE_SEMANTIC_DIR",
                ]
                .iter()
                .any(|name| key != name && key.eq_ignore_ascii_case(name))
            }));
        }
        let package = cmd.get_cwd().context("missing working directory")?;
        ensure!(normal(package.strip_prefix(&self.sources)?, 2));
        ensure!(cmd.get_env("CARGO_MANIFEST_DIR").as_deref() == Some(package.as_os_str()));
        ensure!(cmd.get_env("SKYFORGE_REGISTRY_CGU").as_deref() == Some("1".as_ref()));
        ensure!(cmd.get_env("RUSTC_BOOTSTRAP").is_none());
        ensure!(cmd.get_env("SKYFORGE_SEMANTIC_DIR").is_none());
        let args = cmd
            .get_args()
            .map(|s| s.to_str().context("non-Unicode argument"))
            .collect::<Result<Vec<_>>>()?;
        ensure!(args.contains(&"--emit=dep-info,metadata,link"));
        ensure!(!args.iter().any(|s| s.starts_with("--target")
            || s.starts_with("--codegen")
            || (s.starts_with("-C") && *s != "-C")));
        for pair in args.windows(2).filter(|a| a[0] == "-C") {
            ensure!(matches!(
                pair[1].split_once('=').map(|p| p.0),
                Some(
                    "opt-level"
                        | "embed-bitcode"
                        | "metadata"
                        | "strip"
                        | "codegen-units"
                        | "panic"
                        | "debug-assertions"
                        | "overflow-checks"
                        | "extra-filename"
                )
            ));
        }
        let out = Path::new(
            args.windows(2)
                .find(|p| p[0] == "--out-dir")
                .context("missing out-dir")?[1],
        );
        let build = out.ancestors().nth(3).context("unsupported layout")?;
        ensure!(build.ends_with("release/build") && out.is_absolute());
        let unit = unit_dir(out, build)?;
        let hash = args
            .iter()
            .find_map(|s| s.strip_prefix("extra-filename=-"))
            .context("missing hash")?;
        ensure!(is_hash(hash));
        let name = format!("{}-{hash}", target.crate_name());
        ensure!(normal(Path::new(&name), 1));

        // This is a routing key. Rustc validates the options and the query
        // graph. Every proc macro sees the current environment and inputs.
        let compiler = self
            .compiler
            .get_or_init(|| digest(Path::new(cmd.get_program())).ok())
            .context("unidentified compiler")?;
        let mut h = Hasher::new_derive_key("Skyforge registry CGUs v1");
        h.update(compiler.as_bytes());
        for data in [
            self.version.as_bytes(),
            self.sysroot.as_os_str().as_encoded_bytes(),
            package.as_os_str().as_encoded_bytes(),
            unit.as_bytes(),
            name.as_bytes(),
        ] {
            field(&mut h, data);
        }
        let key = h.finalize();
        let dir = self.dir.with_file_name("cgu-v1");
        let root = dir.join(&key.to_hex()[..32]);
        root.to_str().context("non-Unicode cache root")?;
        for path in [dir.parent().context("invalid cache path")?, &dir, &root] {
            if let Err(err) = fs::create_dir(path)
                && err.kind() != io::ErrorKind::AlreadyExists
            {
                return Err(err.into());
            }
            ensure!(stage::directory(path));
        }
        let work = root.join("working");
        let start = Instant::now();
        let mut delay = Duration::from_millis(2);
        while let Err(err) = fs::create_dir(&work) {
            if delay == Duration::from_millis(2) && recover(&work).is_ok() {
                continue;
            }
            if err.kind() != io::ErrorKind::AlreadyExists
                || start.elapsed() >= Duration::from_secs(4)
            {
                self.codegen.busy.fetch_add(1, Relaxed);
                return Err(err.into());
            }
            std::thread::sleep(delay);
            delay = (delay * 2).min(Duration::from_millis(32));
        }
        let mut stage = Stage {
            work,
            owner: None,
            key,
            private: out.to_owned(),
            previous: HashSet::new(),
            names: [
                format!("{name}.d"),
                format!("lib{name}.rlib"),
                format!("lib{name}.rmeta"),
            ],
        };
        // Directory creation reserves a single writer. Shared liveness
        // handles are only for recovery, never to queue another compiler.
        let lease = tempfile::Builder::new()
            .prefix("owner-")
            .tempfile_in(&stage.work)?;
        lease.as_file().try_lock_shared()?;
        stage.owner = Some(lease.keep()?);
        fs::create_dir(stage.work.join("out"))?;
        let next = stage.work.join("next");
        let ready = root.join("ready");
        if ready.exists() {
            fs::rename(&ready, &next)?;
            ensure!(stage::directory(&next));
            let path = next.join("seal");
            let meta = path.symlink_metadata()?;
            ensure!(meta.is_file() && meta.len() == 40);
            let mut seal = [0; 40];
            File::open(path)?.read_exact(&mut seal)?;
            ensure!(seal == stage.seal()?);
            if trace {
                for file in objects(&next) {
                    if let Ok(handle) = Handle::from_path(file) {
                        stage.previous.insert(handle);
                    }
                }
            }
            self.codegen.loaded.fetch_add(1, Relaxed);
        } else {
            fs::create_dir(&next)?;
        }
        Ok(stage)
    }
}

// A killed Cargo may leave rustc running. Reclaim only a stale reservation
// for which *both* processes have released the unique owner file. Detach
// it by rename before recursively removing any files.
fn recover(work: &Path) -> Result<()> {
    let meta = work.symlink_metadata()?;
    ensure!(meta.is_dir() && stage::plain(&meta) && meta.modified()?.elapsed()?.as_secs() > 86400);
    let mut owner = None;
    for item in fs::read_dir(work)? {
        let item = item?;
        if stage::owner(&item.file_name()) {
            ensure!(owner.replace(item).is_none());
        }
    }
    if let Some(owner) = owner {
        let meta = owner.path().symlink_metadata()?;
        ensure!(
            meta.is_file() && stage::plain(&meta) && meta.modified()?.elapsed()?.as_secs() > 86400
        );
        let f = File::open(owner.path())?;
        f.try_lock()?;
        ensure!(owner.path().exists());
        let old = tempfile::tempdir_in(work.parent().context("invalid stage")?)?;
        fs::rename(work, old.path().join("stale"))?;
        drop(f);
    } else {
        fs::remove_dir(work)?;
    }
    Ok(())
}

fn objects(next: &Path) -> impl Iterator<Item = PathBuf> {
    walkdir::WalkDir::new(next.join("inc"))
        .min_depth(3)
        .max_depth(3)
        .into_iter()
        .flatten()
        .filter(|e| {
            e.file_type().is_file() && e.path().extension().is_some_and(|s| s == "o" || s == "obj")
        })
        .map(|e| e.into_path())
}

impl Stage {
    fn install(&self, i: usize) -> Result<()> {
        let src = self.work.join("out").join(&self.names[i]);
        ensure!(src.symlink_metadata()?.is_file());
        let mut file = NamedTempFile::new_in(&self.private)?;
        if i == 0 {
            let text = fs::read_to_string(&src)?;
            let mut rules = text.splitn(4, "\n\n");
            for name in &self.names {
                let from = self.work.join("out").join(name);
                let suffix = rules
                    .next()
                    .context("missing rule")?
                    .strip_prefix(from.to_str().context("invalid source")?)
                    .filter(|s| s.starts_with(": "))
                    .context("unexpected rule")?;
                writeln!(file, "{}{suffix}\n", self.private.join(name).display())?;
            }
            file.write_all(rules.next().context("missing dep-info")?.as_bytes())?;
        } else {
            io::copy(&mut File::open(src)?, &mut file)?;
        }
        file.persist(self.private.join(&self.names[i]))?;
        Ok(())
    }

    fn seal(&self) -> Result<[u8; 40]> {
        let mut h = Hasher::new();
        h.update(self.key.as_bytes());
        let bytes = tree_digest(&self.work.join("next/inc"), &mut h, 256 * MIB)?;
        let mut seal = [0; 40];
        seal[..8].copy_from_slice(&bytes.to_le_bytes());
        seal[8..].copy_from_slice(h.finalize().as_bytes());
        Ok(seal)
    }

    fn commit(&mut self, stats: &Stats, trace: bool) -> Result<()> {
        let checked = self.work.join("checked");
        ensure!(checked.symlink_metadata()?.is_file());
        let mut prefix = String::new();
        File::open(checked)?.take(129).read_to_string(&mut prefix)?;
        ensure!(prefix.len() <= 128 && prefix.starts_with("s-") && prefix.ends_with('-'));
        let next = self.work.join("next");
        ensure!(next.symlink_metadata()?.is_dir());
        let seal = self.seal()?;
        // rustc can warn on a failed final rename and still exit successfully.
        // Only publish the exact finalized session the driver inspected.
        let mut sessions = walkdir::WalkDir::new(next.join("inc"))
            .min_depth(2)
            .max_depth(2)
            .into_iter()
            .flatten()
            .filter(|e| {
                e.file_type().is_dir()
                    && e.file_name()
                        .to_str()
                        .is_some_and(|s| s.starts_with(&prefix) && !s.ends_with("working"))
            });
        let session = sessions.next().context("no finalized session")?;
        ensure!(sessions.next().is_none());
        for name in ["dep-graph.bin", "query-cache.bin", "work-products.bin"] {
            ensure!(session.path().join(name).symlink_metadata()?.is_file());
        }
        if trace {
            for path in objects(&next) {
                if path.parent() == Some(session.path()) {
                    stats.objects.fetch_add(1, Relaxed);
                    if Handle::from_path(path).is_ok_and(|h| self.previous.contains(&h)) {
                        stats.reused.fetch_add(1, Relaxed);
                    }
                }
            }
        }
        self.previous.clear();
        let mut file = NamedTempFile::new_in(&next)?;
        file.write_all(&seal)?;
        drop(file.persist(next.join("seal"))?);
        fs::rename(next, self.work.with_file_name("ready"))?;
        stats.stored.fetch_add(1, Relaxed);
        Ok(())
    }
}

fn prune(dir: &Path) -> Result<()> {
    ensure!(dir.parent().is_some_and(stage::directory) && stage::directory(dir));
    let mut snapshots = Vec::new();
    let mut total = 0u64;
    for entry in fs::read_dir(dir)?.flatten() {
        if !stage::unit(&entry.path()) {
            continue;
        }
        let root = entry.path();
        let work = root.join("working");
        if work.exists() {
            let _ = recover(&work);
        }
        let path = root.join("ready");
        let seal = path.join("seal");
        if !stage::directory(&path)
            || !seal
                .symlink_metadata()
                .is_ok_and(|m| stage::plain(&m) && m.is_file() && m.len() == 40)
        {
            continue;
        }
        let Ok(time) = seal.metadata().and_then(|m| m.modified()) else {
            continue;
        };
        let mut bytes = [0; 8];
        if File::open(seal)
            .and_then(|mut f| f.read_exact(&mut bytes))
            .is_ok()
        {
            let size = u64::from_le_bytes(bytes).min(256 * MIB);
            total = total.saturating_add(size);
            snapshots.push((time, size, path));
        }
    }
    if total > BUDGET {
        snapshots.sort_unstable();
        for (snapshots_time, size, path) in snapshots {
            if total <= BUDGET * 3 / 4 {
                break;
            }
            let work = path.with_file_name("working");
            if fs::create_dir(&work).is_ok() {
                if stage::directory(&path)
                    && path
                        .join("seal")
                        .symlink_metadata()
                        .and_then(|m| m.modified())
                        .ok()
                        == Some(snapshots_time)
                    && fs::remove_dir_all(&path).is_ok()
                {
                    total -= size;
                }
                let _ = fs::remove_dir(work);
            }
        }
    }
    Ok(())
}
