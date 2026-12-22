//! Pinned rustc only. Persist a matched graph and query cache without keeping
//! a compiler resident. Never synthesize query keys, values or work products.
use rustc_interface::interface::Config;
use rustc_middle::ty::TyCtxt;
use std::{
    env, fs, io,
    path::{Path, PathBuf},
    process,
};

const FILES: [&str; 2] = ["dep-graph.bin", "query-cache.bin"];

fn primary() -> bool {
    env::var_os("CARGO_PRIMARY_PACKAGE").as_deref() == Some("1".as_ref())
        && env::var_os("CARGO_CRATE_NAME")
            .is_none_or(|s| !s.to_string_lossy().starts_with("build_script_"))
}

// The argument check is only for coordinating a cold start. After parsing,
// validate the real crate type and target before enabling any checkpoint.
fn frontend_candidate(args: &[String]) -> bool {
    if args.iter().any(|a| a == "--test") {
        return true;
    }
    if !primary() {
        return false;
    }
    let mut types = args
        .iter()
        .enumerate()
        .filter_map(|(i, arg)| match arg.as_str() {
            "--crate-type" => args.get(i + 1).map(String::as_str),
            s => s.strip_prefix("--crate-type="),
        });
    matches!(types.next(), Some("lib" | "rlib" | "bin")) && types.next().is_none()
}

/// Coordinate an explicitly requested cold start before rustc admission.
/// This hash decides only who briefly waits. It never identifies artifacts.
/// Readers still use the compiler's actual options hash and dependency graph.
pub fn elect(args: &[String], trace: bool) -> Option<fs::File> {
    use std::hash::{DefaultHasher, Hash, Hasher};
    use std::time::{Duration, Instant};

    let root = PathBuf::from(env::var_os("SKYFORGE_FRONTEND_DIR")?);
    let limit = env::var("SKYFORGE_FRONTEND_WAIT_MS")
        .ok()?
        .parse::<u64>()
        .ok()
        .filter(|n| (1..=2000).contains(n))?;
    // Cargo can retry a long Windows invocation via @cargo-argfile.
    // Inspect just that bounded format for scheduling. The compiler
    // still receives the original arguments and performs expansion.
    let expanded = cargo_skyforge::inspect_cargo_args(args.get(1..)?);
    let args = expanded.as_deref().unwrap_or(args);
    if !root.is_absolute()
        || env::var_os("SKYFORGE_SESSION_DRIVER").as_deref() != Some("1".as_ref())
        || !frontend_candidate(args)
        || args.iter().any(|a| a.starts_with("--remap-path-prefix"))
    {
        return None;
    }
    let local = Path::new(args.iter().find_map(|s| {
        s.strip_prefix("-C")
            .unwrap_or(s)
            .strip_prefix("incremental=")
    })?);
    if !local
        .components()
        .any(|part| part == std::path::Component::Normal("frontend-v1".as_ref()))
        || fs::read_dir(local).is_ok_and(|mut entries| entries.next().is_some())
    {
        return None;
    }
    let name = args.windows(2).find(|pair| pair[0] == "--crate-name")?;
    let mut hash = DefaultHasher::new();
    (
        env!("SKYFORGE_COMPILER_ID"),
        &name[1],
        args.iter()
            .find(|s| s.starts_with("metadata=") || s.starts_with("-Cmetadata=")),
    )
        .hash(&mut hash);
    // Bounded stripe count. Never unlink a lock file under open handles.
    // An exited process releases ownership even after panic or termination.
    let locks = root.join("flights-v1");
    fs::create_dir_all(&locks).ok()?;
    let path = locks.join(format!("{:02x}.lock", hash.finish() % 64));
    let file = fs::OpenOptions::new()
        .create(true)
        .truncate(false)
        .read(true)
        .write(true)
        .open(path)
        .ok()?;
    match file.try_lock() {
        Ok(()) => {
            if trace {
                eprintln!("skyforge: frontend flight=producer");
            }
            return Some(file);
        }
        Err(fs::TryLockError::WouldBlock) => {}
        Err(_) => return None,
    }
    // All followers can proceed together on publication. Slow or failed
    // producers only cost a bounded wait, followed by normal compilation.
    let start = Instant::now();
    let budget = Duration::from_millis(limit);
    let outcome = loop {
        match file.try_lock_shared() {
            Ok(()) => break "released",
            Err(fs::TryLockError::WouldBlock) => {}
            Err(_) => return None,
        }
        let Some(left) = budget.checked_sub(start.elapsed()) else {
            break "timeout";
        };
        std::thread::sleep(left.min(Duration::from_millis(2)));
    };
    if trace {
        eprintln!(
            "skyforge: frontend flight={outcome} wait_us={}",
            start.elapsed().as_micros()
        );
    }
    None
}

// Cargo selects a separate output namespace for this opt-in session mode.
// Do not change path semantics in normal targets or for custom mappings.
// This happens after rustc's option parser, but before building the SourceMap
// or opening an incremental session, so mirror its working_dir construction.
fn frontend_store(config: &mut Config) -> Option<PathBuf> {
    use rustc_structures::CrateType;

    let root = PathBuf::from(env::var_os("SKYFORGE_FRONTEND_DIR")?);
    let opts = &mut config.opts;
    if !root.is_absolute()
        || !(opts.test
            || (primary()
                && matches!(
                    opts.crate_types.as_slice(),
                    [CrateType::Rlib | CrateType::Executable]
                )))
        || env::var_os("SKYFORGE_SESSION_DRIVER").as_deref() != Some("1".as_ref())
        || !opts.remap_path_prefix.is_empty()
        || opts.unstable_opts.remap_cwd_prefix.is_some()
        || !opts
            .incremental
            .as_ref()?
            .components()
            .any(|part| part == std::path::Component::Normal("frontend-v1".as_ref()))
    {
        return None;
    }
    let cwd = env::current_dir().ok()?;
    opts.unstable_opts.remap_cwd_prefix = Some("/skyforge/src".into());
    opts.working_dir = opts
        .file_path_mapping()
        .to_real_filename(&rustc_span::RealFileName::empty(), &cwd);

    // Feed the same marker into Cargo freshness even if a user copies an
    // output tree. Do not let native objects cross this checkpoint boundary.
    let prior = config.track_state.take();
    config.track_state = Some(Box::new(move |sess| {
        if let Some(track) = prior {
            track(sess);
        }
        use rustc_span::Symbol;
        sess.env_depinfo.borrow_mut().insert((
            Symbol::intern("SKYFORGE_FRONTEND_DIR"),
            env::var("SKYFORGE_FRONTEND_DIR")
                .ok()
                .map(|v| Symbol::intern(&v)),
        ));
    }));
    Some(root.join("frontend-v1"))
}

pub struct Checkpoint {
    slot: PathBuf,
    frontend: bool,
    working: std::sync::OnceLock<PathBuf>,
    final_hash: std::sync::OnceLock<String>,
    offered: std::sync::OnceLock<()>,
}

impl Checkpoint {
    pub fn prepare(config: &mut Config, trace: bool) -> Option<Self> {
        let root = frontend_store(config);
        let frontend = root.is_some();
        let root = root.or_else(|| env::var_os("SKYFORGE_SEMANTIC_DIR").map(PathBuf::from))?;
        let local = config.opts.incremental.as_ref()?;
        if !root.is_absolute() || config.opts.crate_name.is_none() {
            return None;
        }
        // A routing hint only. rustc rechecks its header, options and dep graph.
        let key = format!(
            "{}-{:016x}",
            env!("SKYFORGE_COMPILER_ID"),
            config.opts.dep_tracking_hash(false).as_u64()
        );
        let mut slot = root.join(&key);
        if slot.is_dir() {
            match restore(&slot, local) {
                Ok(restored) => {
                    if trace && restored {
                        eprintln!("skyforge: semantic restored=1");
                    }
                    return None;
                }
                Err(e) => {
                    if trace {
                        eprintln!("skyforge: semantic restore failed: {e}");
                    }
                    if !frontend {
                        return None;
                    }
                    // A torn publication or damaged frame must not poison
                    // all future cold starts. Keep one bounded alternate
                    // without removing or replacing a reader's files.
                    slot = root.join(format!("{key}-recovery"));
                    if slot.is_dir() {
                        if restore(&slot, local).unwrap_or(false) && trace {
                            eprintln!("skyforge: semantic restored=1 recovery=1");
                        }
                        return None;
                    }
                }
            }
        }
        Some(Self {
            slot,
            frontend,
            working: Default::default(),
            final_hash: Default::default(),
            offered: Default::default(),
        })
    }

    pub fn after_parse(&self, local: Option<&Path>, trace: bool) -> bool {
        if self.frontend
            && self.slot.is_dir()
            && local.is_some_and(|path| restore(&self.slot, path).unwrap_or(false))
        {
            if trace {
                eprintln!("skyforge: semantic restored=1 after_parse=1");
            }
            return true;
        }
        false
    }

    pub fn observe(&self, tcx: TyCtxt<'_>) {
        if let Some(session) = tcx.incr_comp_session {
            let _ = self
                .working
                .set(session.new_session_directory.to_path_buf());
        }
    }

    // Ask at the same boundary as Linker::codegen_and_build_linker.
    // For crates emitting metadata this hash is not ready after analysis.
    #[cfg(skyforge_shared)]
    pub fn capture_hash(&self, tcx: TyCtxt<'_>) {
        if self.working.get().is_some()
            && env::var_os("SKYFORGE_FRONTEND_HANDOFF").as_deref() == Some("prejoin".as_ref())
            && env::var_os("SKYFORGE_GRAPH_WRITES").is_none()
            && tcx.dcx().has_errors_or_delayed_bugs().is_none()
        {
            use rustc_data_structures::base_n::{ToBaseN, CASE_INSENSITIVE};
            let svh = tcx.crate_hash(rustc_span::def_id::LOCAL_CRATE);
            let _ = self.final_hash.set(
                svh.as_u128()
                    .to_base_fixed_len(CASE_INSENSITIVE)
                    .to_string(),
            );
        }
    }

    pub fn offered(&self) -> bool {
        self.offered.get().is_some()
    }

    // In the pinned rustc, TyCtxt::finish closes the result cache and finishes
    // graph encoding before Linker::link calls join_codegen. Metadata and CGUs
    // are still being produced. Only expose the two closed query files in
    // their own directory. Never rename or traverse the working session.
    pub fn offer(&self, incr: &rustc_session::IncrCompSession, trace: bool) -> io::Result<bool> {
        let (Some(work), Some(hash)) = (self.working.get(), self.final_hash.get()) else {
            return Ok(false);
        };
        if work != &*incr.new_session_directory || self.offered() {
            return Ok(false);
        }
        // On ReFS a peer mapping a hard-linked graph can prevent the
        // producer from finalizing its session directory. Publish only
        // after rustc's rename on unknown Windows filesystems.
        #[cfg(all(skyforge_shared, windows))]
        if !cargo_skyforge::local_ntfs(&fs::File::open(work.join(FILES[0]))?) {
            return Ok(false);
        }
        let started = std::time::Instant::now();
        let unit = name(work.parent().ok_or_else(invalid)?)?;
        let prefix = name(work)?.strip_suffix("working").ok_or_else(invalid)?;
        fs::create_dir_all(self.slot.parent().ok_or_else(invalid)?)?;
        let won = install(&self.slot, |stage| {
            let to = stage.join(unit).join(format!("{prefix}{hash}"));
            fs::create_dir_all(&to)?;
            link_pair(work, &to)
        })?;
        if won {
            let _ = self.offered.set(());
            if trace {
                eprintln!(
                    "skyforge: frontend handoff=prejoin publish_us={}",
                    started.elapsed().as_micros()
                );
            }
        }
        Ok(won)
    }

    // The compiler has exited its global context and finalized the session.
    // Match the unique timestamp/random pair, never the newest directory.
    pub fn publish(&self, trace: bool) -> io::Result<()> {
        let Some(work) = self.working.get() else {
            return Ok(());
        };
        if self.slot.is_dir() {
            return Ok(());
        }
        let unit = work.parent().ok_or_else(invalid)?;
        let prefix = name(work)?.strip_suffix("working").ok_or_else(invalid)?;
        for entry in fs::read_dir(unit)? {
            let entry = entry?;
            let path = entry.path();
            if entry.file_type()?.is_dir()
                && name(&path)?.starts_with(prefix)
                && !name(&path)?.ends_with("-working")
            {
                fs::create_dir_all(self.slot.parent().ok_or_else(invalid)?)?;
                let won = install(&self.slot, |stage| {
                    let to = stage.join(name(unit)?).join(name(&path)?);
                    fs::create_dir_all(&to)?;
                    link_pair(&path, &to)
                })?;
                if won && trace {
                    eprintln!("skyforge: semantic published=1");
                }
                break;
            }
        }
        Ok(())
    }
}

fn invalid() -> io::Error {
    io::Error::other("invalid semantic checkpoint")
}

fn name(path: &Path) -> io::Result<&str> {
    path.file_name()
        .and_then(|v| v.to_str())
        .filter(|s| {
            !s.is_empty()
                && s.bytes()
                    .all(|b| b.is_ascii_alphanumeric() || b == b'_' || b == b'-')
        })
        .ok_or_else(invalid)
}

fn single_dir(root: &Path) -> io::Result<PathBuf> {
    if !root.symlink_metadata()?.is_dir() {
        return Err(invalid());
    }
    let mut entries = fs::read_dir(root)?;
    let entry = entries.next().ok_or_else(invalid)??;
    if entries.next().is_some() || !entry.file_type()?.is_dir() {
        return Err(invalid());
    }
    Ok(entry.path())
}

fn restore(slot: &Path, local: &Path) -> io::Result<bool> {
    let archived = single_dir(slot)?;
    let unit = local.join(name(&archived)?);
    if unit.exists() {
        return Ok(false);
    }
    let session = single_dir(&archived)?;
    let session_name = name(&session)?;
    let (stem, suffix) = session_name.rsplit_once('-').ok_or_else(invalid)?;
    if !stem.starts_with("s-") || stem.matches('-').count() != 2 || suffix == "working" {
        return Err(invalid());
    }
    fs::create_dir_all(local)?;
    install(&unit, |stage| {
        let dir = stage.join(session_name);
        fs::create_dir(&dir)?;
        fs::File::create_new(stage.join(format!("{stem}.lock")))?;
        link_pair(&session, &dir)
    })
}

fn link_pair(from: &Path, to: &Path) -> io::Result<()> {
    for file in FILES {
        let src = from.join(file);
        if !src.symlink_metadata()?.is_file() {
            return Err(invalid());
        }
        #[cfg(skyforge_shared)]
        cargo_skyforge::validate_pinned_frame(fs::File::open(&src)?, file.as_ref())?;
        let dest = to.join(file);
        if fs::hard_link(&src, &dest).is_err() {
            fs::copy(src, dest)?;
        }
    }
    Ok(())
}

// Both readers and competing publishers see either no directory or a complete pair.
fn install(dest: &Path, write: impl FnOnce(&Path) -> io::Result<()>) -> io::Result<bool> {
    let stage = dest.with_extension(format!("{}-working", process::id()));
    fs::create_dir(&stage)?;
    let result = write(&stage).and_then(|()| fs::rename(&stage, dest));
    if result.is_err() {
        let _ = fs::remove_dir_all(&stage);
        if dest.is_dir() {
            return Ok(false);
        }
    }
    result.map(|()| true)
}
