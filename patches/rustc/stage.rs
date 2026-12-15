//! Exclusive temporary object names for the experimental MSVC driver.
//! A crashed or simultaneous writer leaves the reservation occupied, so
//! the next compiler uses stock temporary names. Only use trusted targets.
use crate::interface::Config;
use rustc_session::{Session, config::OutputType};
use std::{
    env, fs,
    path::{Path, PathBuf},
    sync::Mutex,
    time::SystemTime,
};

enum Reservation {
    Directory(PathBuf),
    Tag(PathBuf),
}

static OWNED: Mutex<Option<Reservation>> = Mutex::new(None);

// The pinned compiler only generates alphanumeric invocation tags. Two
// hyphens cannot collide with it. Check *all* directory entries, including
// aliases and non-UTF-8 names. Punctuation needs no case folding on NTFS.
fn reserve_tag(out: &Path) -> Option<Reservation> {
    let marker = out.join(".sf-temporaries");
    fs::create_dir(&marker).ok()?;
    let vacant = fs::read_dir(out).is_ok_and(|mut entries| {
        entries.all(|entry| {
            entry.is_ok_and(|entry| {
                !entry
                    .file_name()
                    .as_encoded_bytes()
                    .windows(3)
                    .any(|w| w == b".--")
            })
        })
    });
    if vacant {
        Some(Reservation::Tag(marker))
    } else {
        let _ = fs::remove_dir(marker);
        None
    }
}

/// Called only after all normal incremental-link eligibility checks.
pub fn reserve(config: &Config) {
    if !config.opts.test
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
    *OWNED.lock().unwrap() = match env::var("SKYFORGE_OBJECT_STAGE").as_deref() {
        Ok("1") => {
            let dir = out.join(format!(".sf-{id}"));
            fs::create_dir(&dir)
                .ok()
                .map(|_| Reservation::Directory(dir))
        }
        Ok("tag") => reserve_tag(out),
        _ => None,
    };
}

/// Expected parent of the compiler's temporary outputs.
pub fn current() -> Option<PathBuf> {
    match OWNED.lock().unwrap().as_ref()? {
        Reservation::Directory(dir) => Some(dir.clone()),
        Reservation::Tag(marker) => marker.parent().map(Path::to_owned),
    }
}

/// Only directory staging relocates objects away from the output folder.
pub fn separate() -> bool {
    matches!(
        OWNED.lock().unwrap().as_ref(),
        Some(Reservation::Directory(_))
    )
}

/// Reflect the reserved spelling when finding the native symbol list.
pub fn suffix() -> &'static str {
    match OWNED.lock().unwrap().as_ref() {
        Some(Reservation::Directory(_)) => ".sf.rcgu.o",
        Some(Reservation::Tag(_)) => ".--.rcgu.o",
        None => ".sf.o",
    }
}

/// Keep normal invocation randomness on fallback. The compiler's output
/// directory, dep-info and final executable location are never redirected.
pub(crate) fn names(
    temps: Option<PathBuf>,
    random: Option<String>,
) -> (Option<PathBuf>, Option<String>) {
    match OWNED.lock().unwrap().as_ref() {
        Some(Reservation::Directory(dir)) => (Some(dir.clone()), Some("sf".into())),
        Some(Reservation::Tag(_)) => (temps, Some("--".into())),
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
    if let Some(Reservation::Directory(path) | Reservation::Tag(path)) =
        OWNED.lock().unwrap().take()
    {
        let _ = fs::remove_dir(path);
    }
}
