//! Exclusive temporary object names for the experimental MSVC driver.
//! A crashed or simultaneous writer leaves the reservation occupied, so
//! the next compiler uses stock temporary names. Only use trusted targets.
use crate::interface::Config;
extern crate blake3;
use rustc_codegen_ssa::{CompiledModules, CrateInfo};
pub use rustc_incremental::graph::causes;
pub use rustc_incremental::graph::direct_seed;
pub use rustc_incremental::graph::transient;
use rustc_middle::dep_graph::WorkProductMap;
use rustc_session::{
    IncrCompSession, Session,
    config::{OutFileName, OutputFilenames, OutputType},
};
use rustc_structures::CrateType;
pub use rustc_monomorphize::layout::is_family;
#[path = "cleanup.rs"]
mod cleanup;
#[path = "journal.rs"]
mod journal;
#[path = "kept.rs"]
pub mod kept;
#[path = "skyforge_member.rs"]
mod member;
pub use cleanup::Pending;
use std::{
    collections::{BTreeMap, BTreeSet},
    env, fs, io,
    os::windows::{
        ffi::OsStrExt,
        fs::{MetadataExt, OpenOptionsExt},
    },
    path::{Path, PathBuf},
    sync::Mutex,
    time::SystemTime,
};

enum Reservation {
    Directory(PathBuf),
    Tag(PathBuf, String),
    Short {
        scratch: PathBuf,
        output: PathBuf,
        tag: String,
        _guard: fs::File,
    },
}

static OWNED: Mutex<Option<Reservation>> = Mutex::new(None);
static JOURNAL: Mutex<Option<journal::Journal>> = Mutex::new(None);

// Keep the full hash when the crate stem is too long for LINK. Compact
// names have their own reservation tag and never overlap the ordinary
// digest or journal namespace.
const COMPACT: &str = "--c";
const COMPACT_SUFFIX: &str = ".--c.rcgu.o";
const MAX_CGU_NAME: usize = 36; // "sff1" and a 128-bit lowercase hex hash

// The pinned compiler only generates alphanumeric invocation tags. Two
// hyphens cannot collide with it. Check *all* directory entries, including
// aliases and non-UTF-8 names. Punctuation needs no case folding on NTFS.
fn reserve_tag(out: &Path, tag: &str) -> Option<Reservation> {
    let marker = out.join(".sf-temporaries");
    fs::create_dir(&marker).ok()?;
    // A failed compilation can abandon objects in a previous journal
    // namespace. Those files cannot collide with a fresh random tag.
    // Never remove them or bypass the exclusive directory marker.
    let prefix = if tag.starts_with("--j") {
        format!(".{tag}.")
    } else {
        ".--".into()
    };
    let vacant = fs::read_dir(out).is_ok_and(|mut entries| {
        entries.all(|entry| {
            entry.is_ok_and(|entry| {
                !entry
                    .file_name()
                    .as_encoded_bytes()
                    .windows(prefix.len())
                    .any(|w| w.eq_ignore_ascii_case(prefix.as_bytes()))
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

// A workspace below the checkout can have a synthesized parent-relative
// output. Only the exact spelling the sharing plan computed is eligible.
// Recheck the same Cargo directories and reject redirected ancestors.
fn nested_output(out: &Path) -> Option<PathBuf> {
    if env::var("SKYFORGE_INTERNAL_SESSION_SHARE").as_deref() != Ok("1")
        || env::var("SKYFORGE_SESSION_DRIVER").as_deref() != Ok("1")
        || !out.starts_with("..")
    {
        return None;
    }
    let absolute = std::path::absolute(out).ok()?;
    let mut incr = std::ffi::OsString::from("incremental=");
    incr.push(member::profile(&absolute)?.join("incremental"));
    let expected = member::output(
        Path::new(&env::var_os("SKYFORGE_INTERNAL_SOURCE")?),
        &env::current_dir().ok()?,
        Path::new(&env::var_os("CARGO_MANIFEST_DIR")?),
        absolute.as_os_str(),
        &incr,
    )?;
    // Cargo can join `build/<crate>/<hash>` as a single component string
    // with forward slashes. GetFullPathNameW normalizes separators.
    (expected == out).then_some(absolute)
}

/// rustc hashes the temporary *directory*, but deliberately ignores the
/// invocation tag. Use a stable sibling under Cargo's private dev target.
/// Keep the full receipt nonce in the tag and require an empty directory
/// created exclusively for this invocation. Do not reuse abandoned files.
fn reserve_short(out: &Path, tag: &str, suffix: usize) -> Option<Reservation> {
    use std::path::Component;
    if env::var("SKYFORGE_SESSION_DRIVER").as_deref() != Ok("1")
        || (out.components().any(|c| matches!(c, Component::ParentDir | Component::CurDir))
            && nested_output(out).is_none())
    {
        return None;
    }
    let root = out.ancestors().find(|dir| dir.file_name().is_some_and(|s| s == "skyforge-dev"))?;
    let relative = out.strip_prefix(root).ok()?;
    let identity = relative.components().next()?.as_os_str().to_str()?;
    let hex = identity.strip_prefix("s-").unwrap_or(identity);
    if hex.len() != 32 || !hex.bytes().all(|b| b.is_ascii_hexdigit()) {
        return None;
    }
    let hash = blake3::hash(relative.as_os_str().as_encoded_bytes());
    let leaf = |n| root.join(format!(".sf-{n}{}", &hash.to_hex()[..23]));
    if std::path::absolute(leaf(0)).ok()?.as_os_str().encode_wide().count() + 1 + suffix >= 260
        || journal::receipt::guard(root)?.0.metadata().ok()?.volume_serial_number()?
            != journal::receipt::guard(out)?.0.metadata().ok()?.volume_serial_number()?
    {
        return None;
    }
    let mut scratch = leaf(0);
    for n in 1..=4 {
        match fs::create_dir(&scratch) {
            Ok(()) => break,
            Err(e) if n < 4 && e.kind() == io::ErrorKind::AlreadyExists => {
                // A previous process can have died before cleanup.
                // Never open or remove the contents of an old reservation.
                scratch = leaf(n);
            }
            Err(_) => return None,
        }
    }
    let Some((guard, _)) = journal::receipt::guard(&scratch) else {
        let _ = fs::remove_dir(&scratch);
        return None;
    };
    if env::var_os("SKYFORGE_TRACE").is_some() {
        eprintln!("skyforge: measurements scratch_leaf={}", scratch.file_name()?.to_str()?);
    }
    Some(Reservation::Short {
        scratch,
        output: out.to_owned(),
        tag: tag.to_owned(),
        _guard: guard,
    })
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
    let mode = env::var("SKYFORGE_OBJECT_STAGE");
    let mut tag = "--d";
    let mut short = None;
    if matches!(mode.as_deref(), Ok("digest" | "journal")) {
        // MoveFileExW and LINK can have different long-path support.
        // Keep room for the longest ordinary object or symbol name,
        // including the leading separator and terminating NUL. Decline
        // *before* enabling checkpoint deferrals or consuming a receipt.
        let Some(abs) = std::path::absolute(out).ok() else {
            return;
        };
        let name = config
            .opts
            .crate_name
            .as_deref()
            .unwrap_or_else(|| config.input.filestem());
        let stem = name.encode_utf16().count() + config.opts.cg.extra_filename.len();
        let symbols = ".--d.".len() + 64 + ".symbols.o".len();
        // Original CGUs exist before digest naming. A journal tag adds
        // a 32-digit nonce, even for an assembly object.
        let suffix = if mode.as_deref() == Ok("journal") {
            symbols.max(1 + MAX_CGU_NAME + ".--j".len() + 32 + ".rcgu.asm.o".len())
        } else {
            symbols
        };
        if config.opts.unstable_opts.human_readable_cgu_names {
            return;
        }
        let dir = abs.as_os_str().encode_wide().count() + 1;
        let oversized = dir + stem + suffix >= 260;
        if mode.as_deref() == Ok("journal") {
            // Use the same relative directory in both long and short
            // checkouts. Changing it invalidates every codegen unit.
            if env::var("SKYFORGE_BATCH_CGU").as_deref() == Ok("slots")
                && (oversized || env::var("SKYFORGE_INTERNAL_SESSION_SHARE").as_deref() == Ok("1"))
            {
                short = Some(stem + suffix);
            } else if oversized {
                return;
            }
        } else if oversized {
            // A family CGU can occupy 36 characters. Bound it, the
            // compact digest, symbol list and pool paths separately.
            let longest = (stem + 1 + MAX_CGU_NAME + ".--c.rcgu.asm.o".len())
                .max("sf.-h".len() + 64 + COMPACT_SUFFIX.len())
                .max("sf.--c.".len() + 64 + ".symbols.o".len())
                .max(".sf-objects-v1/-h".len() + 64 + ".o".len());
            if dir + longest >= 260 {
                return;
            }
            tag = COMPACT;
        }
    }
    *OWNED.lock().unwrap() = match mode.as_deref() {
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
            let reserved = reserve_tag(out, tag);
            rustc_incremental::graph::digest_link(reserved.is_some(), false);
            reserved
        }
        Ok("journal") => journal::Journal::begin(
            out, id, config.opts.crate_name.as_deref().unwrap_or_else(|| config.input.filestem()),
        ).and_then(|(journal, tag)| {
            let reservation = match short {
                Some(suffix) => reserve_short(out, &tag, suffix)?,
                None => reserve_tag(out, &tag)?,
            };
            // Publish a complete checkpoint at session entry. Otherwise a
            // deferred save can repeat a large change on the next two edits.
            rustc_incremental::graph::digest_link(true, !journal.warm());
            *JOURNAL.lock().unwrap() = Some(journal);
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
    /// Prehashed objects awaiting the validated journal layout.
    pub slots: BTreeMap<String, kept::Source>,
    /// Input names pinned and verified through the end of LINK.
    pub retained: usize,
    /// Modules that LLVM actually optimized this invocation.
    pub fresh: BTreeSet<String>,
    /// Private LINK inputs created from unmodified cached objects.
    pub refreshed: BTreeSet<String>,
    /// Content names already produced by this invocation's copy workers.
    pub copied: BTreeMap<String, PathBuf>,
}

/// One lookup per cached object when scheduling the copy batch. Workers
/// then claim disjoint chunks as usual, without locking the receipt.
pub fn journal_inputs<'a>(
    outputs: &OutputFilenames,
    names: impl Iterator<Item = &'a str>,
    retain: bool,
    old: &Path,
    units: usize,
) -> (BTreeSet<String>, Vec<bool>) {
    let original = (retain && env::var_os("SKYFORGE_CGU_GROUPS").is_some())
        .then(|| rustc_monomorphize::layout::original_names(old, units))
        .flatten();
    let slot = JOURNAL.lock().unwrap();
    let Some(journal) = slot.as_ref() else {
        return Default::default();
    };
    let mut private = BTreeSet::new();
    let mut bound = Vec::new();
    for name in names {
        let previous = journal.previous(&outputs.temp_path_for_cgu(OutputType::Object, name));
        // Family names are already stable and live outside the layout.
        let alias = original.as_ref().is_some_and(|set| !is_family(name) && !set.contains(name));
        if alias || previous == Some(true) {
            private.insert(name.to_owned());
        }
        if retain {
            bound.push(alias || previous.is_some());
        }
    }
    (private, bound)
}

pub use rustc_incremental::graph::digest_reserved;

/// Use rustc's original randomized names if the reservation failed.
pub fn unreserved_digest() -> bool {
    matches!(
        env::var("SKYFORGE_OBJECT_STAGE").as_deref(),
        Ok("digest" | "journal")
    ) && !rustc_incremental::graph::digest_reserved()
}

/// The checked metadata and digest belong to this one open handle.
/// Keep it protected against writes and renames through staging.
pub struct Native {
    pub file: fs::File,
    pub meta: fs::Metadata,
    hash: blake3::Hash,
}

pub fn digest_name(path: &Path, name: &str) -> io::Result<(Native, String)> {
    let input = native_hash(path, name, "o")?;
    let digest = format!("-h{}", input.hash.to_hex());
    Ok((input, digest))
}

fn native_hash(path: &Path, name: &str, ext: &str) -> io::Result<Native> {
    const FILE_SHARE_READ: u32 = 1;
    const OPEN_REPARSE_POINT: u32 = 0x0020_0000;
    let mut input = crate::phases::timed("source_open", || {
        fs::File::options()
            .read(true)
            .share_mode(FILE_SHARE_READ)
            .custom_flags(OPEN_REPARSE_POINT)
            .open(path)
    })?;
    let meta = crate::phases::timed("source_metadata", || input.metadata())?;
    if !meta.is_file() || meta.file_attributes() & 0x400 != 0 {
        return Err(io::Error::other("expected a regular object"));
    }
    let hash = hash_bytes(&mut input, meta.len(), name, ext)?;
    Ok(Native {
        file: input,
        meta,
        hash,
    })
}

fn hash_bytes(input: &mut fs::File, size: u64, name: &str, ext: &str) -> io::Result<blake3::Hash> {
    let mut hash = blake3::Hasher::new();
    hash.update(name.as_bytes()).update(&[0]);
    if ext != "o" {
        hash.update(ext.as_bytes()).update(&[0]);
    }
    let prefix = hash.count();
    crate::phases::timed("hash", || hash.update_reader(input))?;
    if hash.count() - prefix != size {
        return Err(io::Error::other("incomplete native object"));
    }
    crate::phases::object(crate::phases::Object::Hash(size));
    Ok(hash.finalize())
}

/// Keep the synthesized symbol list disjoint across link modes as well.
pub fn symbols_name(stem: &str, bytes: &[u8]) -> String {
    if rustc_incremental::graph::digest_reserved() {
        if suffix() == COMPACT_SUFFIX {
            return format!("sf.--c.{}.symbols.o", blake3::hash(bytes).to_hex());
        }
        format!("{stem}.--d.{}.symbols.o", blake3::hash(bytes).to_hex())
    } else {
        format!("{stem}.sf.symbols.o")
    }
}

// The unshortened name includes the content digest, CGU and crate
// identity. Keep the suffix used to identify the first object when
// preparing the symbol list. Do not touch ordinary compiler temporaries.
pub fn compact_digest(path: PathBuf) -> PathBuf {
    if let Some(leaf) = path.file_name()
        && leaf.as_encoded_bytes().ends_with(COMPACT_SUFFIX.as_bytes())
    {
        let key = blake3::hash(leaf.as_encoded_bytes());
        return path.with_file_name(format!("sf.-h{}{COMPACT_SUFFIX}", key.to_hex()));
    }
    path
}

fn digest_inputs(
    sess: &Session,
    outputs: &OutputFilenames,
    info: &CrateInfo,
    modules: &mut CompiledModules,
    mut names: DigestInputs,
    kept: &mut kept::Inputs,
    local_ntfs: fn(&fs::File) -> bool,
    aliases: Option<BTreeMap<String, String>>,
    move_if_vacant: fn(&Path, &Path) -> bool,
) -> io::Result<()> {
    let mut journal = JOURNAL.lock().unwrap().take();
    let prior = match rustc_session::output::out_filename(
        sess,
        CrateType::Executable,
        outputs,
        info.local_crate_name,
    ) {
        OutFileName::Real(path) => path.metadata().and_then(|m| m.modified()).ok(),
        _ => None,
    };
    // Only the persistent pool bypasses the journal. Session slots
    // must record every use, even for fully retained objects.
    let mut digested = if journal.is_some() { 0 } else { names.retained };
    let mut generated = 0;
    let stage = current().expect("missing digest reservation");
    let mut compared = 0;
    let mut refreshed = 0;
    let mut refreshed_matches = 0;
    let mut planned = 0;
    let mut anchored = 0;
    let mut created = 0;
    let mut checked = 0;
    let mut used = BTreeSet::new();
    if journal.is_some() && !names.copied.is_empty() {
        return Err(io::Error::other("cannot journal pre-named inputs"));
    }
    // On the first link there is no ThinLTO copy plan. Project the LLVM
    // outputs into this host's slots now, or LINK would see every regular
    // module renamed on the first edit. No output name grants a cache hit.
    if journal.is_some()
        && kept.pool.is_none()
        && !kept.active()
        && names.copied.is_empty()
        && env::var("SKYFORGE_BATCH_CGU").as_deref() == Ok("slots")
        && env::var("SKYFORGE_FIRST_LINK").as_deref() != Ok("0")
        && sess.opts.unstable_opts.link_native_libraries
        && info.crate_types == [CrateType::Executable]
    {
        kept.pool = kept::Pool::open(local_ntfs, true, false);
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
            let alias = aliases
                .as_ref()
                .and_then(|m| m.get(&module.name))
                .filter(|n| **n != module.name);
            // Consult the definitive layout after the backend has
            // provided the complete WorkProductMap. Even hits must
            // enter the journal under the name LINK will actually see.
            if ext == "o"
                && let Some(source) = names.slots.remove(&module.name)
            {
                assert!(input.is_none() && kept.slots());
                let entry = journal.as_mut().expect("session inputs require a journal");
                let visible = outputs.temp_path_ext_for_cgu(ext, alias.unwrap_or(&module.name));
                if entry.reusable(&visible, &source.input.hash)
                    && let Some((pin, time)) =
                        kept.pool
                            .as_ref()
                            .unwrap()
                            .cached(&source, &module.name, &visible)
                    && entry.stable(&visible, &source.input.hash, Some(time), false)
                {
                    let key = journal::key(&visible).unwrap();
                    if !used.insert(key) {
                        return Err(io::Error::other("duplicate linker slot"));
                    }
                    compared += 1;
                    planned += usize::from(alias.is_some());
                    anchored += usize::from(alias.is_some());
                    created += usize::from(pin.new);
                    checked += usize::from(pin.compared);
                    assert!(kept.modules.insert(module.name.clone(), pin).is_none());
                    continue;
                }
                // A changed or unavailable input gets its own fresh
                // timestamp, even when restoring an old checkpoint.
                let path = outputs.temp_path_ext_for_cgu(ext, &module.name);
                source.refresh(&path)?;
                names.refreshed.insert(module.name.clone());
                *input = Some(path);
            }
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
            // A changed stable path requires freshly written bytes, either
            // from LLVM or from a new private copy for this link only.
            let generated_here = ext == "o" && names.fresh.contains(&module.name);
            let name = if let Some(entry) = &mut journal {
                // A new helper can rename its entire codegen unit. Bind
                // the receipt to the path LINK will actually see, using
                // the private layout only to propose a name.
                let alias = alias.map(|name| outputs.temp_path_ext_for_cgu(ext, name));
                planned += usize::from(ext == "o" && alias.is_some());
                let input = native_hash(path, &module.name, ext)?;
                let hash = input.hash;
                let copied = ext == "o" && names.refreshed.contains(&module.name);
                let modified = input.meta.modified().ok().filter(|t| precise(*t));
                let new = (generated_here || copied)
                    && prior.zip(modified).is_some_and(|(exe, obj)| obj > exe);
                compared += 1;
                let previous_matches = entry.matched;
                if entry.stable(alias.as_deref().unwrap_or(path), &hash, modified, new) {
                    drop(input);
                    if let Some(target) = alias {
                        if !move_if_vacant(path, &target) {
                            return Err(io::Error::other("cannot reserve a journal input"));
                        }
                        *path = target;
                        anchored += usize::from(ext == "o");
                    }
                    generated += usize::from(generated_here);
                    refreshed += usize::from(copied);
                    refreshed_matches += usize::from(copied && entry.matched != previous_matches);
                    if ext == "o" && kept.slots() {
                        let key = journal::key(path).unwrap();
                        if !used.insert(key) {
                            return Err(io::Error::other("duplicate linker slot"));
                        }
                        kept.project.insert(path.clone(), entry.reusable(path, &hash));
                    }
                    continue;
                }
                format!("-h{}", hash.to_hex())
            } else if generated_here
                && prior.is_some_and(|time| {
                    path.metadata()
                        .and_then(|m| m.modified())
                        .is_ok_and(|t| t > time)
                })
            {
                generated += 1;
                continue;
            } else {
                digest_name(path, &module.name)?.1
            };
            let full = outputs.temp_path_ext_for_cgu(ext, &name);
            let target = if journal.is_some() || ext == "asm.o" {
                // The hash and the journal nonce together can push an
                // otherwise valid MSVC object path past MAX_PATH. Bind
                // both (including the full content hash and extension)
                // into one fixed-size temporary leaf. The directory is
                // still exclusively reserved. Never replace an occupant.
                let leaf = full
                    .file_name()
                    .ok_or_else(|| io::Error::other("missing object name"))?;
                let key = blake3::hash(leaf.as_encoded_bytes());
                stage.join(format!("sf.--h.{}.o", key.to_hex()))
            } else {
                compact_digest(full)
            };
            if !move_if_vacant(path, &target) {
                return Err(io::Error::other(format!(
                    "cannot reserve an immutable object name: {} -> {}",
                    path.display(),
                    target.display()
                )));
            }
            *path = target;
            digested += 1;
        }
    }
    if !names.copied.is_empty() || !names.slots.is_empty() {
        return Err(io::Error::other("unused digest staging record"));
    }
    if env::var_os("SKYFORGE_TRACE").is_some() || env::var_os("SKYFORGE_SESSION_TRACE").is_some() {
        if kept.slots() {
            eprintln!(
                "skyforge: measurements retained_objects={} new_aliases={created} equal_aliases={checked}",
                kept.modules.len()
            );
        }
        eprintln!("skyforge: measurements digested={digested} generated={generated}");
        if let Some(entry) = &journal {
            eprintln!(
                "skyforge: measurements compared={compared} matching={} renamed={digested}",
                entry.matched
            );
            eprintln!("skyforge: measurements refreshed={refreshed}");
            if refreshed_matches > 0 {
                eprintln!("skyforge: measurements refreshed_matches={refreshed_matches}");
            }
            if aliases.is_some() {
                eprintln!("skyforge: measurements anchors={anchored} planned={planned}");
            }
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

/// On a clean exit an experimental worker may seal its last LINK receipt.
pub fn retire_linker() {
    let _ = journal::retire();
}

/// Expected parent of the compiler's temporary outputs.
pub fn current() -> Option<PathBuf> {
    match OWNED.lock().unwrap().as_ref()? {
        Reservation::Directory(dir) => Some(dir.clone()),
        Reservation::Tag(marker, _) => marker.parent().map(Path::to_owned),
        Reservation::Short { scratch, .. } => Some(scratch.clone()),
    }
}

/// Persistent import libraries always belong beside the real output.
pub fn original_output() -> Option<PathBuf> {
    match OWNED.lock().unwrap().as_ref()? {
        Reservation::Short { output, .. } => Some(output.clone()),
        _ => None,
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
        Some(Reservation::Short { tag, .. }) => format!(".{tag}.rcgu.o"),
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
        Some(Reservation::Short { scratch, tag, .. }) => (Some(scratch.clone()), Some(tag.clone())),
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
    kept: &mut kept::Inputs,
    local_ntfs: fn(&fs::File) -> bool,
    move_if_vacant: fn(&Path, &Path) -> bool,
) {
    if rustc_incremental::graph::digest_reserved() {
        let aliases =
            if JOURNAL.lock().unwrap().is_some() && env::var_os("SKYFORGE_CGU_GROUPS").is_some() {
                incr.and_then(|s| rustc_monomorphize::layout::anchors(s, products, true))
            } else {
                None
            };
        if let Err(error) = digest_inputs(
            sess,
            outputs,
            info,
            modules,
            names,
            kept,
            local_ntfs,
            aliases,
            move_if_vacant,
        ) {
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

fn precise(t: SystemTime) -> bool {
    t <= SystemTime::now()
        && t.duration_since(SystemTime::UNIX_EPOCH)
            .is_ok_and(|d| !d.subsec_nanos().is_multiple_of(10_000_000))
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
    // Journal mode already checked the guarded file handle and assigned
    // a content name to every ambiguous input, before recording its name.
    if JOURNAL.lock().unwrap().is_some()
        || path
            .metadata()
            .ok()
            .and_then(|m| m.modified().ok())
            .is_some_and(precise)
    {
        return true;
    }

    let id = SystemTime::now()
        .duration_since(SystemTime::UNIX_EPOCH)
        .unwrap_or_default()
        .as_nanos();
    let mut fallback = path.with_extension(format!("{}-{id}.o", std::process::id()));
    if suffix() == COMPACT_SUFFIX {
        // An imprecise timestamp must still force a fresh name. Fold the
        // process and time suffix into the hash to stay within the bound.
        let key = blake3::hash(fallback.as_os_str().as_encoded_bytes());
        fallback = path.with_file_name(format!("sf.--t.{}.o", key.to_hex()));
    }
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
    rustc_incremental::graph::digest_link(false, false);
    JOURNAL.lock().unwrap().take();
    let path = match OWNED.lock().unwrap().take() {
        Some(Reservation::Directory(path) | Reservation::Tag(path, _)) => path,
        Some(Reservation::Short { scratch, .. }) => scratch,
        None => return,
    };
    let _ = fs::remove_dir(path);
}
