//! Exclusive temporary object names for the experimental MSVC driver.
//! A crashed or simultaneous writer leaves the reservation occupied, so
//! the next compiler uses stock temporary names. Only use trusted targets.
use crate::interface::Config;
extern crate blake3;
use rustc_codegen_ssa::{CompiledModules, CrateInfo};
pub use rustc_incremental::graph::transient;
use rustc_middle::dep_graph::WorkProductMap;
use rustc_session::{
    IncrCompSession, Session,
    config::{OutFileName, OutputFilenames, OutputType},
};
use rustc_structures::CrateType;
#[path = "cleanup.rs"]
mod cleanup;
#[path = "journal.rs"]
mod journal;
pub use cleanup::Pending;
use std::{
    collections::{BTreeMap, BTreeSet},
    env, fs, io,
    os::windows::fs::{MetadataExt, OpenOptionsExt},
    path::{Path, PathBuf},
    sync::Mutex,
    time::SystemTime,
};

enum Reservation {
    Directory(PathBuf),
    Tag(PathBuf, String),
}

static OWNED: Mutex<Option<Reservation>> = Mutex::new(None);
static JOURNAL: Mutex<Option<journal::Journal>> = Mutex::new(None);

// The pinned compiler only generates alphanumeric invocation tags. Two
// hyphens cannot collide with it. Check *all* directory entries, including
// aliases and non-UTF-8 names. Punctuation needs no case folding on NTFS.
fn reserve_tag(out: &Path, tag: &str) -> Option<Reservation> {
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
        Some(Reservation::Tag(marker, tag.to_owned()))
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
        Ok("digest") => {
            // A switch back to tag staging can restore a much older
            // checkpoint under the original name. Separate *all* inputs,
            // including freshly generated ones, across those two modes.
            let reserved = reserve_tag(out, "--d");
            rustc_incremental::graph::digest_link(reserved.is_some());
            reserved
        }
        Ok("journal") => journal::Journal::begin().and_then(|(journal, tag)| {
            let reservation = reserve_tag(out, &tag)?;
            *JOURNAL.lock().unwrap() = Some(journal);
            rustc_incremental::graph::digest_link(true);
            Some(reservation)
        }),
        Ok("tag" | "group" | "delta") => reserve_tag(out, "--"),
        _ => None,
    };
}

/// Evidence passed directly from one successful backend join to LINK.
/// An absent plan requires hashing every input at the end of codegen.
#[derive(Default)]
pub struct DigestInputs {
    /// Modules that LLVM actually optimized this invocation.
    pub fresh: BTreeSet<String>,
    /// Content names already produced by this invocation's copy workers.
    pub copied: BTreeMap<String, PathBuf>,
}

pub use rustc_incremental::graph::digest_reserved;

/// Use rustc's original randomized names if the reservation failed.
pub fn unreserved_digest() -> bool {
    matches!(
        env::var("SKYFORGE_OBJECT_STAGE").as_deref(),
        Ok("digest" | "journal")
    ) && !rustc_incremental::graph::digest_reserved()
}

// Name the exact LINK input. The name is scoped to the current invocation's
// reserved tag. It never grants a cache hit or overwrites another object.
/// Hold the checked source against writes and renames through native
/// materialization. Reject redirections even inside a trusted target.
pub fn digest_name(path: &Path, name: &str) -> io::Result<(fs::File, String)> {
    let (file, digest) = native_hash(path, name, "o")?;
    Ok((file, format!("-h{}", digest.to_hex())))
}

fn native_hash(path: &Path, name: &str, ext: &str) -> io::Result<(fs::File, blake3::Hash)> {
    const FILE_SHARE_READ: u32 = 1;
    const OPEN_REPARSE_POINT: u32 = 0x0020_0000;
    let mut input = fs::File::options()
        .read(true)
        .share_mode(FILE_SHARE_READ)
        .custom_flags(OPEN_REPARSE_POINT)
        .open(path)?;
    let meta = input.metadata()?;
    if !meta.is_file() || meta.file_attributes() & 0x400 != 0 {
        return Err(io::Error::other("expected a regular object"));
    }
    let mut hash = blake3::Hasher::new();
    hash.update(name.as_bytes()).update(&[0]);
    if ext != "o" {
        hash.update(ext.as_bytes()).update(&[0]);
    }
    if io::copy(&mut input, &mut hash)? != meta.len() {
        return Err(io::Error::other("incomplete native object"));
    }
    Ok((input, hash.finalize()))
}

/// Keep the synthesized symbol list disjoint across link modes as well.
pub fn symbols_name(stem: &str, bytes: &[u8]) -> String {
    if rustc_incremental::graph::digest_reserved() {
        format!("{stem}.--d.{}.symbols.o", blake3::hash(bytes).to_hex())
    } else {
        format!("{stem}.sf.symbols.o")
    }
}

fn digest_inputs(
    sess: &Session,
    outputs: &OutputFilenames,
    info: &CrateInfo,
    modules: &mut CompiledModules,
    mut names: DigestInputs,
    move_if_vacant: fn(&Path, &Path) -> bool,
) -> io::Result<()> {
    let mut journal = JOURNAL.lock().unwrap().take();
    let prior = match rustc_session::output::out_filename(
        sess,
        CrateType::Executable,
        outputs,
        info.local_crate_name,
    ) {
        OutFileName::Real(path) => {
            if let Some(entry) = &mut journal {
                entry.bind(&path);
            }
            path.metadata().and_then(|m| m.modified()).ok()
        }
        _ => None,
    };
    let mut digested = 0;
    let mut generated = 0;
    let stage = current().expect("missing digest reservation");
    let mut compared = 0;
    if journal.is_some() && !names.copied.is_empty() {
        return Err(io::Error::other("cannot journal pre-named inputs"));
    }
    for module in modules
        .modules
        .iter_mut()
        .chain(&mut modules.allocator_module)
    {
        for (ext, input) in [
            ("o", &mut module.object),
            ("asm.o", &mut module.global_asm_object),
        ] {
            let Some(path) = input else { continue };
            if ext == "o"
                && let Some(ready) = names.copied.remove(&module.name)
            {
                if ready != *path || path.parent() != Some(stage.as_path()) {
                    return Err(io::Error::other("mismatched digest staging record"));
                }
                digested += 1;
                continue;
            }
            if path.parent() != Some(stage.as_path())
                || *path != outputs.temp_path_ext_for_cgu(ext, &module.name)
            {
                return Err(io::Error::other(
                    "unexpected object outside the digest reservation",
                ));
            }
            // Preserve one stable path only for a newly generated LLVM object
            // that is strictly newer than the image. The coarse-clock check
            // in prepare() still applies. A reversion cannot take that path.
            let new = ext == "o"
                && names.fresh.contains(&module.name)
                && prior.is_some_and(|time| {
                    path.metadata()
                        .and_then(|m| m.modified())
                        .is_ok_and(|t| t > time)
                });
            let name = if let Some(entry) = &mut journal {
                let hash = native_hash(path, &module.name, ext)?.1;
                compared += 1;
                if entry.stable(&hash, new) {
                    generated += usize::from(new);
                    continue;
                }
                format!("-h{}", hash.to_hex())
            } else if new {
                generated += 1;
                continue;
            } else {
                digest_name(path, &module.name)?.1
            };
            let target = outputs.temp_path_ext_for_cgu(ext, &name);
            if !move_if_vacant(path, &target) {
                return Err(io::Error::other("cannot reserve an immutable object name"));
            }
            *path = target;
            digested += 1;
        }
    }
    if !names.copied.is_empty() {
        return Err(io::Error::other("unused digest staging record"));
    }
    if env::var_os("SKYFORGE_TRACE").is_some() || env::var_os("SKYFORGE_SESSION_TRACE").is_some() {
        eprintln!("skyforge: measurements digested={digested} generated={generated}");
        if let Some(entry) = &journal {
            eprintln!(
                "skyforge: measurements compared={compared} matching={} renamed={digested}",
                entry.matched
            );
        }
    }
    *JOURNAL.lock().unwrap() = journal;
    Ok(())
}

/// Call only after LINK has completed without errors.
pub fn linked() {
    if let Some(entry) = JOURNAL.lock().unwrap().take() {
        entry.commit();
    }
}

/// Expected parent of the compiler's temporary outputs.
pub fn current() -> Option<PathBuf> {
    match OWNED.lock().unwrap().as_ref()? {
        Reservation::Directory(dir) => Some(dir.clone()),
        Reservation::Tag(marker, _) => marker.parent().map(Path::to_owned),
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
pub fn suffix() -> String {
    match OWNED.lock().unwrap().as_ref() {
        Some(Reservation::Directory(_)) => ".sf.rcgu.o".into(),
        Some(Reservation::Tag(_, tag)) => format!(".{tag}.rcgu.o"),
        None => ".sf.o".into(),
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
        Some(Reservation::Tag(_, tag)) => (temps, Some(tag.clone())),
        None => (temps, random),
    }
}

fn regular(path: &Path) -> Option<fs::Metadata> {
    let meta = cleanup::open(path, 0)?.metadata().ok()?;
    (meta.is_file() && meta.file_attributes() & 0x400 == 0).then_some(meta)
}

/// A renamed input must be newer than the previous image or a hard
/// link to our own old work product. Never rely on size or mtime alone
/// to identify an old object. prepare() also checks clock precision.
fn identifiable(path: &Path, name: &str, incr: &IncrCompSession, prior: SystemTime) -> Option<()> {
    let file = regular(path)?;
    if file.modified().ok()? > prior {
        return Some(());
    }
    let old = regular(
        &incr
            .old_session_directory
            .as_ref()?
            .join(format!("{name}.o")),
    )?;
    (file.volume_serial_number()? == old.volume_serial_number()?
        && file.file_index()? == old.file_index()?)
    .then_some(())
}

/// Change only the temporary object path, after the backend has saved
/// all work products. The actual CGU name, object contents, timestamps,
/// ordering and rustc's cache paths must survive unmodified.
pub fn anchor(
    sess: &Session,
    incr: Option<&IncrCompSession>,
    outputs: &OutputFilenames,
    info: &CrateInfo,
    modules: &mut CompiledModules,
    products: &WorkProductMap,
    names: DigestInputs,
    move_if_vacant: fn(&Path, &Path) -> bool,
) {
    if rustc_incremental::graph::digest_reserved() {
        if let Err(error) = digest_inputs(sess, outputs, info, modules, names, move_if_vacant) {
            let _cleanup = pending(modules);
            sess.dcx()
                .fatal(format!("could not name LINK inputs: {error}"));
        }
        return;
    }
    let delta = match env::var("SKYFORGE_OBJECT_STAGE").as_deref() {
        Ok("delta") => true,
        Ok("group") => false,
        _ => return,
    };
    if suffix() != ".--.rcgu.o" {
        return;
    }
    let (Some(incr), Some(stage)) = (incr, current()) else {
        return;
    };
    let Some(mut names) = rustc_monomorphize::layout::anchors(incr, products, delta) else {
        return;
    };
    let OutFileName::Real(exe) = rustc_session::output::out_filename(
        sess,
        CrateType::Executable,
        outputs,
        info.local_crate_name,
    ) else {
        return;
    };
    let prior = match exe.metadata().and_then(|m| m.modified()) {
        Ok(time) => Some(time),
        Err(e) if e.kind() == std::io::ErrorKind::NotFound => None,
        Err(_) => return,
    };
    if modules.modules.len() != names.len() {
        return;
    }
    let mut moves = Vec::with_capacity(names.len());
    for module in &mut modules.modules {
        let Some(name) = names.remove(&module.name) else {
            return;
        };
        let Some(path) = module.object.as_mut() else {
            return;
        };
        if path.parent() != Some(stage.as_path())
            || *path != outputs.temp_path_for_cgu(OutputType::Object, &module.name)
        {
            return;
        }
        if name == module.name {
            continue;
        }
        if prior.is_some_and(|time| identifiable(path, &module.name, incr, time).is_none()) {
            return;
        }
        // Decoding guarantees disjoint source and destination names.
        let alias = outputs.temp_path_for_cgu(OutputType::Object, &name);
        moves.push((path, alias));
    }
    let planned = moves.len();
    let mut changed = 0;
    for (path, alias) in moves {
        if move_if_vacant(path, &alias) {
            *path = alias;
            changed += 1;
        }
    }
    if env::var_os("SKYFORGE_TRACE").is_some() || env::var_os("SKYFORGE_SESSION_TRACE").is_some() {
        eprintln!("skyforge: measurements anchors={changed} planned={planned}");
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

    // The link will see an unrecorded path. Forget the entire receipt.
    JOURNAL.lock().unwrap().take();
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

/// LINK can raise a fatal compiler diagnostic before rustc's normal
/// object cleanup. Remember only this invocation's actual linker inputs
/// in the reserved directory. Never enumerate or remove an old alias.
pub fn pending(modules: &CompiledModules) -> Pending {
    let mut inputs = Pending::default();
    if let Some(stage) = current() {
        for path in modules
            .modules
            .iter()
            .chain(&modules.allocator_module)
            .flat_map(|m| m.object.iter().chain(&m.global_asm_object))
        {
            if path.parent() == Some(stage.as_path()) {
                inputs.track(path);
            }
        }
    }
    inputs
}

/// Remove only the empty directory we created. Never remove a peer's files.
pub fn clear() {
    rustc_incremental::graph::digest_link(false);
    JOURNAL.lock().unwrap().take();
    if let Some(Reservation::Directory(path) | Reservation::Tag(path, _)) =
        OWNED.lock().unwrap().take()
    {
        let _ = fs::remove_dir(path);
    }
}
