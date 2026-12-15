//! Exclusive temporary object directory for the experimental MSVC driver.
//! The driver runs one compiler at a time. A crashed or simultaneous writer
//! leaves the path occupied, so the next compiler uses stock temporary names.
use crate::interface::Config;
use rustc_session::{Session, config::OutputType};
use std::{
    env, fs,
    path::{Path, PathBuf},
    sync::Mutex,
    time::SystemTime,
};

static OWNED: Mutex<Option<PathBuf>> = Mutex::new(None);

/// Called only after all normal incremental-link eligibility checks.
pub fn reserve(config: &Config) {
    if env::var("SKYFORGE_OBJECT_STAGE").as_deref() != Ok("1")
        || !config.opts.test
        || config.output_file.is_some()
        || config.opts.unstable_opts.temps_dir.is_some()
        || !config
            .opts
            .output_types
            .iter()
            .all(|(k, p)| matches!(k, OutputType::Exe | OutputType::DepInfo) && p.is_none())
    {
        return;
    }
    let Some(out) = &config.output_dir else {
        return;
    };
    let Some(id) = config.opts.cg.extra_filename.strip_prefix('-') else {
        return;
    };
    if id.len() != 16 || !id.as_bytes().iter().all(u8::is_ascii_hexdigit) {
        return;
    }
    let dir = out.join(format!(".sf-{id}"));
    if fs::create_dir(&dir).is_ok() {
        *OWNED.lock().unwrap() = Some(dir);
    }
}

/// The path belongs to this compiler only after successful create_dir.
pub fn current() -> Option<PathBuf> {
    OWNED.lock().unwrap().clone()
}

/// Keep normal invocation randomness on fallback. The compiler's output
/// directory, dep-info and final executable location are never redirected.
pub(crate) fn names(
    temps: Option<PathBuf>,
    random: Option<String>,
) -> (Option<PathBuf>, Option<String>) {
    match current() {
        Some(dir) => (Some(dir), Some("sf".into())),
        None => (temps, random),
    }
}

/// An imprecise timestamp cannot identify a changed object for LINK.
/// Give just that object a new name or fail before touching the output.
pub fn prepare(
    sess: &Session,
    stage: &Path,
    path: &mut PathBuf,
    move_if_vacant: fn(&Path, &Path) -> bool,
) -> bool {
    if path.parent() != Some(stage) {
        sess.dcx().fatal("unexpected location for a staged object");
    }
    let now = SystemTime::now();
    if path
        .metadata()
        .ok()
        .and_then(|m| m.modified().ok())
        .is_some_and(|t| {
            t <= now
                && t.duration_since(SystemTime::UNIX_EPOCH)
                    .is_ok_and(|d| !d.subsec_nanos().is_multiple_of(10_000_000))
        })
    {
        return true;
    }

    let id = now
        .duration_since(SystemTime::UNIX_EPOCH)
        .unwrap_or_default()
        .as_nanos();
    let fallback = path.with_extension(format!("{}-{id}.o", std::process::id()));
    if !move_if_vacant(path, &fallback) {
        sess.dcx()
            .fatal("could not isolate an object with uncertain timestamp");
    }
    *path = fallback;
    false
}

/// Remove only the empty directory we created. Never remove a peer's files.
pub fn clear() {
    if let Some(path) = OWNED.lock().unwrap().take() {
        let _ = fs::remove_dir(path);
    }
}
