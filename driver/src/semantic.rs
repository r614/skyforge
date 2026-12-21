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

// Cargo selects a separate output namespace for this opt-in session mode.
// Do not change path semantics in normal targets or for custom mappings.
// This happens after rustc's option parser, but before building the SourceMap
// or opening an incremental session, so mirror its working_dir construction.
fn frontend_store(config: &mut Config) -> Option<PathBuf> {
    let root = PathBuf::from(env::var_os("SKYFORGE_FRONTEND_DIR")?);
    let opts = &mut config.opts;
    if !root.is_absolute()
        || !opts.test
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
    working: Option<PathBuf>,
}

impl Checkpoint {
    pub fn prepare(config: &mut Config, trace: bool) -> Option<Self> {
        let root = frontend_store(config)
            .or_else(|| env::var_os("SKYFORGE_SEMANTIC_DIR").map(PathBuf::from))?;
        let local = config.opts.incremental.as_ref()?;
        if !root.is_absolute() || config.opts.crate_name.is_none() {
            return None;
        }
        // A routing hint only. rustc rechecks its header, options and dep graph.
        let slot = root.join(format!(
            "{}-{:016x}",
            env!("SKYFORGE_COMPILER_ID"),
            config.opts.dep_tracking_hash(false).as_u64()
        ));
        if slot.is_dir() {
            match restore(&slot, local) {
                Ok(true) if trace => eprintln!("skyforge: semantic restored=1"),
                Err(e) => eprintln!("skyforge: semantic restore failed: {e}"),
                _ => {}
            }
            None
        } else {
            Some(Self {
                slot,
                working: None,
            })
        }
    }

    pub fn observe(&mut self, tcx: TyCtxt<'_>) {
        if let Some(session) = tcx.incr_comp_session {
            self.working = Some(session.new_session_directory.to_path_buf());
        }
    }

    // The compiler has exited its global context and finalized the session.
    // Match the unique timestamp/random pair, never the newest directory.
    pub fn publish(&self, trace: bool) -> io::Result<()> {
        let Some(work) = &self.working else {
            return Ok(());
        };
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
