//! One bounded, temporary file held open by the foreground launcher.
//! File identity stays live until the session ends, including after a
//! compiler exits. Never accept a path from a project or overwrite a
//! pre-existing file. No receipt is needed to build a correct program.
use std::{
    env,
    fs::File,
    hash::{BuildHasher, Hasher, RandomState},
    io::{self, Read, Write},
    os::windows::fs::{MetadataExt, OpenOptionsExt},
};

pub const TOKEN: &str = "SKYFORGE_LINK_RECEIPT";
pub const SLOTS: &str = "SKYFORGE_LINK_SLOTS";
const MAGIC: &[u8; 8] = b"SFLINK03";
const TEMPORARY: u32 = 0x100;
// Keep the 40-byte header. Encoding the 128-bit owner nonce as bytes
// leaves room for eight independent 16-bit publication counts.
pub const TARGETS: usize = 8;
const COUNTS: usize = MAGIC.len() + 16;
pub const HEADER: usize = COUNTS + 2 * TARGETS;

// Uniqueness only. File creation is exclusive, and the receiver checks
// the volume and file ID of the still-open temporary file.
pub fn nonce() -> u64 {
    RandomState::new().build_hasher().finish()
}

fn path(key: &str) -> std::path::PathBuf {
    env::temp_dir().join(format!("skyforge-link-{key}.tmp"))
}

// A private sibling of the receipt. The launcher keeps the directory
// from being renamed, and the compiler reopens and verifies the ID. No
// path from the receipt, project or previous compiler is interpreted.
#[allow(dead_code)]
pub struct Owner {
    dir: std::path::PathBuf,
    file: Option<File>,
    id: String,
}

fn directory(token: &str) -> Option<std::path::PathBuf> {
    (token.len() == 56 && token.bytes().all(|b| b.is_ascii_hexdigit()))
        .then(|| env::temp_dir().join(format!("skyforge-objects-{}", &token[..32])))
}

pub(crate) fn guard(dir: &std::path::Path) -> Option<(File, String)> {
    const SHARE_READ_WRITE: u32 = 1 | 2;
    const BACKUP_SEMANTICS: u32 = 0x0200_0000;
    const OPEN_REPARSE_POINT: u32 = 0x0020_0000;
    let file = File::options()
        .read(true)
        .share_mode(SHARE_READ_WRITE)
        .custom_flags(BACKUP_SEMANTICS | OPEN_REPARSE_POINT)
        .open(dir)
        .ok()?;
    let m = file.metadata().ok()?;
    if !m.is_dir() || m.file_attributes() & 0x400 != 0 {
        return None;
    }
    Some((
        file,
        format!("{:08x}{:016x}", m.volume_serial_number()?, m.file_index()?),
    ))
}

#[allow(dead_code)]
pub fn create_slots(token: &str) -> Option<(Owner, String)> {
    let dir = directory(token)?;
    std::fs::create_dir(&dir).ok()?;
    let Some((file, id)) = guard(&dir) else {
        let _ = std::fs::remove_dir(dir);
        return None;
    };
    let dir = dir.canonicalize().ok()?;
    if guard(&dir)?.1 != id {
        return None;
    }
    Some((
        Owner {
            dir,
            file: Some(file),
            id: id.clone(),
        },
        id,
    ))
}

#[allow(dead_code)]
pub fn slots() -> Option<(std::path::PathBuf, File)> {
    let dir = directory(&env::var(TOKEN).ok()?)?;
    let (file, id) = guard(&dir)?;
    (env::var(SLOTS).ok()? == id).then_some((dir, file))
}

impl Drop for Owner {
    fn drop(&mut self) {
        if !guard(&self.dir).is_some_and(|(_, id)| id == self.id) {
            return;
        }
        // Do not recurse, change file attributes or touch unexpected
        // entries. The files can have other names in rustc's cache.
        if let Ok(items) = std::fs::read_dir(&self.dir) {
            for item in items.flatten() {
                let leaf = item.file_name();
                if leaf
                    .to_str()
                    .and_then(|s| s.strip_prefix("-h"))
                    .and_then(|s| s.strip_suffix(".o"))
                    .is_some_and(|s| s.len() == 64 && s.bytes().all(|b| b.is_ascii_hexdigit()))
                    && item
                        .metadata()
                        .is_ok_and(|m| m.is_file() && m.file_attributes() & 0x400 == 0)
                {
                    let _ = std::fs::remove_file(item.path());
                }
            }
        }
        // Close our no-delete guard before removing the empty directory.
        drop(self.file.take());
        let _ = std::fs::remove_dir(&self.dir);
    }
}

fn identity(file: &File) -> Option<String> {
    let meta = file.metadata().ok()?;
    if !meta.is_file()
        || meta.file_attributes() & (TEMPORARY | 0x400) != TEMPORARY
        || meta.number_of_links() != Some(1)
    {
        return None;
    }
    Some(format!(
        "{:08x}{:016x}",
        meta.volume_serial_number()?,
        meta.file_index()?
    ))
}

#[allow(dead_code)]
pub fn create() -> io::Result<(File, String)> {
    create_for((u128::from(nonce()) << 64) | u128::from(nonce()))
}

fn create_for(owner: u128) -> io::Result<(File, String)> {
    const DELETE_ON_CLOSE: u32 = 0x0400_0000;
    let key = format!("{owner:032x}");
    let mut file = File::options()
        .read(true)
        .write(true)
        .create_new(true)
        .attributes(TEMPORARY)
        .custom_flags(DELETE_ON_CLOSE)
        .open(path(&key))?;
    let id = identity(&file).ok_or_else(|| io::Error::other("unsupported session volume"))?;
    let mut header = [0; HEADER];
    header[..MAGIC.len()].copy_from_slice(MAGIC);
    header[MAGIC.len()..COUNTS].copy_from_slice(&owner.to_le_bytes());
    file.write_all(&header)?;
    Ok((file, key + &id))
}

// Stable directory only. The launcher still exclusively creates a fresh
// DELETE_ON_CLOSE file and empty spool. Never open an abandoned spool.
// A collision or competing host gets an ordinary private namespace.
#[allow(dead_code)]
pub fn resume() -> Option<(File, String, Owner, String)> {
    use std::hash::{DefaultHasher, Hash};
    let mut hash = DefaultHasher::new();
    env::current_dir().ok()?.hash(&mut hash);
    let owner = (u128::from(u64::from_le_bytes(*b"SFLINK05")) << 64) | u128::from(hash.finish());
    let (file, token) = create_for(owner).ok()?;
    let (slots, name) = create_slots(&token)?;
    Some((file, token, slots, name))
}

#[allow(dead_code)]
pub fn claim() -> Option<(File, String, [u16; TARGETS])> {
    const OPEN_REPARSE_POINT: u32 = 0x0020_0000;
    let token = env::var(TOKEN).ok()?;
    if token.len() != 56 || !token.bytes().all(|b| b.is_ascii_hexdigit()) {
        return None;
    }
    let (key, id) = token.split_at(32);
    let mut file = File::options()
        .read(true)
        .write(true)
        .custom_flags(OPEN_REPARSE_POINT)
        .open(path(key))
        .ok()?;
    file.try_lock().ok()?;
    if identity(&file)? != id {
        return None;
    }
    let mut header = [0; HEADER];
    file.read_exact(&mut header).ok()?;
    let owner = u128::from_str_radix(key, 16).ok()?;
    if &header[..MAGIC.len()] != MAGIC || header[MAGIC.len()..COUNTS] != owner.to_le_bytes() {
        return None;
    }
    let mut counts = [0; TARGETS];
    for (count, pair) in counts.iter_mut().zip(header[COUNTS..].chunks_exact(2)) {
        *count = u16::from_le_bytes([pair[0], pair[1]]);
    }
    Some((file, token, counts))
}

// The caller holds the receipt lock from selection through publication.
// Zero means that the old payload must never supply a link namespace.
#[allow(dead_code)]
pub fn publish(file: &mut File, slot: usize, count: u16) -> io::Result<()> {
    use std::io::{Seek, SeekFrom};
    assert!(slot < TARGETS);
    file.seek(SeekFrom::Start((COUNTS + 2 * slot) as u64))?;
    file.write_all(&count.to_le_bytes())
}
