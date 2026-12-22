//! Read one closed Skyforge baseline as the previous rustc session.
//! A baseline has the same trust requirements as rustc's own incremental
//! directory. These checks constrain paths and ordinary races. They cannot
//! authenticate a malicious compiler cache or sandbox an in-process macro.
extern crate windows;

use self::windows::Win32::{
    Foundation::HANDLE,
    Storage::FileSystem::{
        FILE_ATTRIBUTE_REPARSE_POINT, FILE_FLAG_BACKUP_SEMANTICS, FILE_FLAG_OPEN_REPARSE_POINT,
        FILE_SHARE_DELETE, FILE_SHARE_READ, FILE_SHARE_WRITE, GetFinalPathNameByHandleW,
        GetVolumeInformationByHandleW, VOLUME_NAME_NT,
    },
};
use rustc_data_structures::flock::LockedDir;
use rustc_middle::dep_graph::{WorkProduct, WorkProductId};
use rustc_session::{
    IncrCompSession, Session,
    config::{Lto, OutputType},
};
use std::{
    collections::BTreeSet,
    env,
    fs::{self, File},
    io::{ErrorKind, Read},
    os::windows::{
        fs::{MetadataExt, OpenOptionsExt},
        io::AsRawHandle,
    },
    path::Path,
    sync::OnceLock,
};

// The experimental driver consumes the raw argument once, before @file
// expansion. Never enable this path on a reusable compiler worker. The
// handles are deliberately pinned until this single compiler exits.
static KEY: OnceLock<u64> = OnceLock::new();
static DESTINATION: OnceLock<Vec<File>> = OnceLock::new();
static SOURCE: OnceLock<Source> = OnceLock::new();

/// Consider one sibling baseline for a single, non-worker test compile.
/// The key is a selector. rustc still checks the session and all inputs.
pub fn direct_seed(key: u64) {
    KEY.set(key).expect("only one Skyforge seed per compiler");
}

struct Source {
    _pins: Vec<File>,
    files: BTreeSet<String>,
    thin: bool,
}

// A dedicated family name has a different width from rustc's ordinary
// base-36 CGUs. Accept only the canonical spelling emitted by families.rs.
// An uppercase variant would alias the lowercase path on NTFS.
pub(crate) fn cgu_name(name: &str) -> bool {
    base36(name, 25)
        || name.strip_prefix("sff1").is_some_and(|digits| {
            digits.len() == 32
                && digits
                    .bytes()
                    .all(|b| b.is_ascii_digit() || (b'a'..=b'f').contains(&b))
        })
}

fn tag(path: &Path, prefix: &str) -> Option<()> {
    let hash = path.file_name()?.to_str()?.strip_prefix(prefix)?;
    (hash.len() == 16
        && hash
            .bytes()
            .all(|c| c.is_ascii_digit() || (b'a'..=b'f').contains(&c)))
    .then_some(())
}

fn base36(s: &str, len: usize) -> bool {
    s.len() == len
        && s.bytes()
            .all(|c| c.is_ascii_lowercase() || c.is_ascii_digit())
        && u128::from_str_radix(s, 36).is_ok()
}

fn directory(path: &Path) -> Option<File> {
    let d = File::options()
        // Attribute-only handles do not reserve this name against rename.
        .read(true)
        .share_mode(FILE_SHARE_READ.0 | FILE_SHARE_WRITE.0)
        .custom_flags(FILE_FLAG_OPEN_REPARSE_POINT.0 | FILE_FLAG_BACKUP_SEMANTICS.0)
        .open(path)
        .ok()?;
    let m = d.metadata().ok()?;
    (m.is_dir() && m.file_attributes() & FILE_ATTRIBUTE_REPARSE_POINT.0 == 0).then_some(d)
}

fn local_ntfs(dir: &File) -> Option<()> {
    let handle = HANDLE(dir.as_raw_handle());
    let mut path = [0; 1024];
    // SAFETY: the handle and both bounded output slices live through the calls.
    let len = unsafe { GetFinalPathNameByHandleW(handle, &mut path, VOLUME_NAME_NT) } as usize;
    if len == 0 || len >= path.len() {
        return None;
    }
    let path = String::from_utf16(&path[..len]).ok()?;
    let (device, _) = path
        .strip_prefix(r"\Device\HarddiskVolume")?
        .split_once('\\')?;
    if device.is_empty() || !device.bytes().all(|c| c.is_ascii_digit()) || path.contains(':') {
        return None;
    }
    let mut fs = [0; 32];
    // SAFETY: this is the same open directory and a bounded output slice.
    unsafe { GetVolumeInformationByHandleW(handle, None, None, None, None, Some(&mut fs)) }.ok()?;
    fs[..5]
        .iter()
        .copied()
        .eq("NTFS\0".encode_utf16())
        .then_some(())
}

// Check the original spelling too. Windows verbatim joins can normalize
// ".." before the first filesystem operation. Only a pre-existing private
// tree is a valid destination. Fail closed before rustc creates anything
// there if it could instead be addressing a baseline through a redirect.
fn destination(tree: &Path, crate_dir: &Path) -> Option<Vec<File>> {
    let raw = tree.to_str()?;
    let disk = raw.strip_prefix(r"\\?\").unwrap_or(raw);
    if !tree.is_absolute()
        || !disk.as_bytes().first()?.is_ascii_alphabetic()
        || disk.as_bytes().get(1) != Some(&b':')
        || !matches!(disk.as_bytes().get(2), Some(b'\\' | b'/'))
        || disk
            .get(3..)?
            .split(['\\', '/'])
            .any(|s| s.is_empty() || s.contains(':') || s.ends_with([' ', '.']))
        || crate_dir.parent()? != tree
    {
        return None;
    }
    tag(tree, "tree-")?;
    tag(tree.parent()?, "unit-")?;
    let (name, suffix) = crate_dir.file_name()?.to_str()?.rsplit_once('-')?;
    if name.is_empty()
        || !name.chars().all(|c| c.is_alphanumeric() || c == '_')
        || !base36(suffix, 13)
    {
        return None;
    }
    let mut pins = Vec::new();
    for dir in tree
        .ancestors()
        .collect::<Vec<_>>()
        .into_iter()
        .rev()
        .skip(1)
    {
        pins.push(directory(dir)?);
    }
    match fs::create_dir(crate_dir) {
        Ok(()) => {}
        Err(e) if e.kind() == ErrorKind::AlreadyExists => {}
        Err(_) => return None,
    }
    pins.push(directory(crate_dir)?);
    for entry in crate_dir.read_dir().ok()? {
        let m = entry.ok()?.metadata().ok()?;
        if m.file_attributes() & FILE_ATTRIBUTE_REPARSE_POINT.0 != 0 {
            return None;
        }
    }
    Some(pins)
}

pub(crate) fn prepare(sess: &Session, crate_dir: &Path) {
    if KEY.get().is_some() {
        let Some(pins) = destination(sess.opts.incremental.as_deref().unwrap(), crate_dir) else {
            sess.dcx()
                .fatal("unsafe or unavailable private Skyforge incremental destination");
        };
        DESTINATION
            .set(pins)
            .expect("only one Skyforge destination per compiler");
    }
}

fn eligible(sess: &Session) -> bool {
    let outputs = &sess.opts.output_types;
    sess.opts.test
        && sess.target.is_like_msvc
        && sess.opts.target_triple.to_string() == "x86_64-pc-windows-msvc"
        && outputs.len() == 2
        && outputs.contains_key(&OutputType::Exe)
        && outputs.contains_key(&OutputType::DepInfo)
        && outputs.values().all(Option::is_none)
        && sess.io.output_file.is_none()
        && !sess.opts.cg.save_temps
        && sess.opts.cg.linker.is_none()
        && sess.opts.cg.linker_flavor.is_none()
        && !sess.opts.cg.linker_plugin_lto.enabled()
        && !sess.opts.unstable_opts.human_readable_cgu_names
        && !sess.opts.unstable_opts.no_link
        && sess.opts.unstable_opts.codegen_backend.is_none()
        && !matches!(sess.lto(), Lto::Fat)
        && env::var_os("SKYFORGE_MSVC_INCREMENTAL").is_none()
}

fn finalized(name: &str) -> Option<String> {
    let (stem, hash) = name.rsplit_once('-')?;
    let (time, random) = stem.strip_prefix("s-")?.split_once('-')?;
    (base36(time, 10)
        && base36(random, 7)
        && u32::from_str_radix(random, 36).is_ok()
        && base36(hash, 25))
    .then(|| format!("{stem}.lock"))
}

// rustc opens its existing lock read/write but never truncates it.
// Graph, query and index files must be private to the closed producer.
// Only object and pre-LTO files can be linked into *new* private names.
// NTFS requires share-delete on these to let any reader retire its
// ordinary temporary links. No handle grants a concurrent data writer.
enum Kind {
    Lock,
    Index,
    Linkable,
}

fn pin(path: &Path, kind: Kind) -> Option<File> {
    let share = match kind {
        Kind::Lock => FILE_SHARE_WRITE.0,
        Kind::Index => 0,
        Kind::Linkable => FILE_SHARE_DELETE.0,
    };
    let f = File::options()
        .read(true)
        .share_mode(FILE_SHARE_READ.0 | share)
        .custom_flags(FILE_FLAG_OPEN_REPARSE_POINT.0)
        .open(path)
        .ok()?;
    let m = f.metadata().ok()?;
    if !m.is_file()
        || m.file_attributes() & FILE_ATTRIBUTE_REPARSE_POINT.0 != 0
        || (m.len() == 0) != matches!(kind, Kind::Lock)
        || (!matches!(kind, Kind::Linkable) && m.number_of_links() != Some(1))
        || (matches!(kind, Kind::Linkable) && m.permissions().readonly())
    {
        return None;
    }
    Some(f)
}

// ThinLTOKeysMap::load_from_file in the pinned LLVM backend assumes
// each line has exactly two fields. A malformed one would panic before
// LLVM could decide which modules it can actually reuse.
fn thin_keys(file: &File) -> Option<()> {
    let mut text = String::new();
    file.take(1024 * 1024 + 1).read_to_string(&mut text).ok()?;
    if text.len() > 1024 * 1024 || !text.ends_with('\n') {
        return None;
    }
    for line in text.lines() {
        let (module, key) = line.split_once(' ')?;
        if module.is_empty() || key.is_empty() || key.contains(' ') {
            return None;
        }
    }
    Some(())
}

fn inventory(dir: &Path, pins: &mut Vec<File>) -> Option<BTreeSet<String>> {
    let mut files = BTreeSet::new();
    for entry in dir.read_dir().ok()? {
        let name = entry.ok()?.file_name().into_string().ok()?;
        if files.len() >= 8192 {
            return None;
        }
        let kind = match name.as_str() {
            "dep-graph.bin"
            | "query-cache.bin"
            | "work-products.bin"
            | "thin-lto-past-keys.bin"
            | "skyforge-groups-v1.bin"
            | "skyforge-groups-v2.bin"
            | "skyforge-link-v1.bin"
            | "skyforge-lto-v1.bin"
            | "skyforge-candidate-v1.bin" => Kind::Index,
            _ => {
                let (cgu, ext) = name.split_once('.')?;
                if !cgu_name(cgu) || !matches!(ext, "o" | "asm.o" | "pre-lto.bc") {
                    return None;
                }
                Kind::Linkable
            }
        };
        let file = pin(&dir.join(&name), kind)?;
        if name == "thin-lto-past-keys.bin" {
            thin_keys(&file)?;
        }
        pins.push(file);
        files.insert(name);
    }
    ["dep-graph.bin", "query-cache.bin", "work-products.bin"]
        .iter()
        .all(|name| files.contains(*name))
        .then_some(files)
}

pub(crate) fn select(sess: &Session, private: &Path, new: &Path) -> Option<LockedDir> {
    let key = *KEY.get()?;
    if !eligible(sess) {
        return None;
    }
    // A failed attempt to lock an existing private history must not
    // switch this compilation to a different lineage.
    let lock = format!(
        "{}.lock",
        new.file_name()?.to_str()?.strip_suffix("-working")?
    );
    for entry in private.read_dir().ok()? {
        let entry = entry.ok()?;
        if entry.file_name() != new.file_name()? && entry.file_name() != lock.as_str() {
            return None;
        }
    }
    local_ntfs(DESTINATION.get()?.last()?)?;
    let tree = private.parent()?;
    tag(tree, "tree-")?;
    let unit = tree.parent()?;
    tag(unit, "unit-")?;
    let base = unit.join(format!("base-{key:016x}"));
    let mut pins = vec![directory(&base)?];
    let mut roots = base.read_dir().ok()?;
    let name = private.file_name()?;
    if roots.next()?.ok()?.file_name() != name || roots.next().is_some() {
        return None;
    }
    let dir = base.join(name);
    pins.push(directory(&dir)?);
    let mut session = None;
    let mut lock = None;
    for entry in dir.read_dir().ok()? {
        let name = entry.ok()?.file_name().into_string().ok()?;
        match name.as_str() {
            "skyforge-checkpoint-v3" | "skyforge-checkpoint-v3-6" | "skyforge-checkpoint-v3-12" => {
                pins.push(pin(&dir.join(name), Kind::Index)?)
            }
            _ if name.ends_with(".lock") && lock.is_none() => lock = Some(name),
            _ if session.is_none() => session = Some((finalized(&name)?, name)),
            _ => return None,
        }
    }
    let (expected, name) = session?;
    if lock? != expected {
        return None;
    }
    let lock = dir.join(expected);
    pins.push(pin(&lock, Kind::Lock)?);
    let path = dir.join(name);
    let old = LockedDir::try_lock(path, &lock, false, false).ok()?;
    pins.push(directory(&old)?);
    let files = inventory(&old, &mut pins)?;
    let thin = !matches!(sess.lto(), Lto::No);
    SOURCE
        .set(Source {
            _pins: pins,
            files,
            thin,
        })
        .ok()?;
    Some(old)
}

pub(crate) fn external(incr: &IncrCompSession) -> bool {
    KEY.get().is_some()
        && incr
            .old_session_directory
            .as_ref()
            .is_some_and(|old| old.parent() != incr.new_session_directory.parent())
}

// Validate names decoded from the index before even joining one to
// a path. ThinLTO reads a derived filename absent from saved_files.
pub(crate) fn product(id: WorkProductId, wp: &WorkProduct) -> bool {
    let Some(source) = SOURCE.get() else {
        return false;
    };
    let cgu = &wp.cgu_name;
    cgu_name(cgu)
        && id == WorkProductId::from_cgu_name(cgu)
        && wp.saved_files.get("o").is_some()
        && wp.saved_files.items().all(|(ext, name)| {
            matches!(ext.as_str(), "o" | "asm.o")
                && *name == format!("{cgu}.{ext}")
                && source.files.contains(name)
        })
        && (!source.thin || source.files.contains(&format!("{cgu}.pre-lto.bc")))
}

pub(crate) fn report(incr: &IncrCompSession, loaded: bool) {
    if KEY.get().is_some()
        && (env::var_os("SKYFORGE_TRACE").is_some()
            || env::var_os("SKYFORGE_SESSION_TRACE").is_some())
    {
        let selected = external(incr);
        eprintln!(
            "skyforge: measurements seed_selected={} seed_loaded={}",
            u8::from(selected),
            u8::from(selected && loaded),
        );
    }
}
