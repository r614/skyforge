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
const MAGIC: &[u8; 8] = b"SFLINK01";
const TEMPORARY: u32 = 0x100;
pub const HEADER: usize = MAGIC.len() + 32;

// Uniqueness only. File creation is exclusive, and the receiver checks
// the volume and file ID of the still-open temporary file.
pub fn nonce() -> u64 {
    RandomState::new().build_hasher().finish()
}

fn path(key: &str) -> std::path::PathBuf {
    env::temp_dir().join(format!("skyforge-link-{key}.tmp"))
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
    const DELETE_ON_CLOSE: u32 = 0x0400_0000;
    let key = format!("{:016x}{:016x}", nonce(), nonce());
    let mut file = File::options()
        .read(true)
        .write(true)
        .create_new(true)
        .attributes(TEMPORARY)
        .custom_flags(DELETE_ON_CLOSE)
        .open(path(&key))?;
    let id = identity(&file).ok_or_else(|| io::Error::other("unsupported session volume"))?;
    file.write_all(MAGIC)?;
    file.write_all(key.as_bytes())?;
    Ok((file, key + &id))
}

#[allow(dead_code)]
pub fn claim() -> Option<File> {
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
    (&header[..8] == MAGIC && &header[8..] == key.as_bytes()).then_some(file)
}
