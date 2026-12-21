//! Optional direct-mapped index for immutable native objects. Only touch
//! unpublished snapshots, never a rustc working directory. A slot is a
//! hard link, so replacing it cannot invalidate previously published links.
use std::{
    env,
    ffi::OsStr,
    fs::{self, File},
    hash::{DefaultHasher, Hasher},
    io::{self, Read},
    path::Path,
};

const MAX_BYTES: u64 = 1 << 20;
const SLOTS: u64 = 1024;

fn plain(meta: &fs::Metadata) -> bool {
    #[cfg(windows)]
    {
        use std::os::windows::fs::MetadataExt;
        if meta.file_attributes() & 0x400 != 0 {
            return false;
        }
    }
    !meta.is_symlink()
}

fn index(store: &Path) -> io::Result<std::path::PathBuf> {
    let dir = store.join("object-slots-v1");
    match fs::create_dir(&dir) {
        Err(e) if e.kind() != io::ErrorKind::AlreadyExists => return Err(e),
        _ => {}
    }
    let meta = dir.symlink_metadata()?;
    if !meta.is_dir() || !plain(&meta) {
        return Err(io::Error::other("invalid object index"));
    }
    Ok(dir)
}

fn same(path: &Path, bytes: &[u8]) -> io::Result<bool> {
    let meta = path.symlink_metadata()?;
    if !plain(&meta) || !meta.is_file() || meta.len() != bytes.len() as u64 {
        return Ok(false);
    }
    let mut buf = [0; 8192];
    let mut f = File::open(path)?;
    for chunk in bytes.chunks(buf.len()) {
        f.read_exact(&mut buf[..chunk.len()])?;
        if &buf[..chunk.len()] != chunk {
            return Ok(false);
        }
    }
    Ok(f.read(&mut buf[..1])? == 0)
}

fn intern(path: &Path, slot: &Path, scratch: &Path, bytes: &[u8]) -> io::Result<bool> {
    // Pin first: even if a concurrent publisher replaces the slot between
    // comparison and rename, the file being installed is the one we read.
    if fs::hard_link(slot, scratch).is_ok() {
        let hit = same(scratch, bytes).unwrap_or(false) && fs::rename(scratch, path).is_ok();
        // POSIX rename can succeed without removing the source when the
        // destination is already another link to the same inode.
        cleanup(scratch)?;
        if hit {
            return Ok(true);
        }
    }
    if fs::hard_link(path, scratch).is_ok() {
        let _ = fs::rename(scratch, slot);
        cleanup(scratch)?;
    }
    Ok(false)
}

fn cleanup(path: &Path) -> io::Result<()> {
    match fs::remove_file(path) {
        Err(e) if e.kind() == io::ErrorKind::NotFound => Ok(()),
        other => other,
    }
}

fn visit(
    dir: &Path,
    depth: u8,
    slots: &Path,
    scratch: &Path,
    bytes: &mut Vec<u8>,
) -> io::Result<()> {
    for item in fs::read_dir(dir)? {
        let item = item?;
        let path = item.path();
        let m = item.metadata()?;
        if !plain(&m) {
            continue;
        }
        if depth < 2 && m.is_dir() {
            visit(&path, depth + 1, slots, scratch, bytes)?;
        } else if depth == 2
            && m.is_file()
            && m.len() <= MAX_BYTES
            && matches!(path.extension().and_then(OsStr::to_str), Some("o" | "obj"))
        {
            bytes.clear();
            File::open(&path)?.take(MAX_BYTES + 1).read_to_end(bytes)?;
            if bytes.len() as u64 != m.len() {
                continue;
            }
            let mut hash = DefaultHasher::new();
            hash.write(bytes);
            let slot = slots.join(format!("{:03x}", hash.finish() % SLOTS));
            intern(&path, &slot, scratch, bytes)?;
        }
    }
    Ok(())
}

pub(super) fn deduplicate(stage: &Path) -> bool {
    if env::var_os("SKYFORGE_DEDUP_OBJECTS").as_deref() != Some(OsStr::new("1")) {
        return true;
    }
    let Some(store) = stage.parent().and_then(Path::parent) else {
        return true;
    };
    let Ok(slots) = index(store) else { return true };
    let scratch = stage.join("object-working");
    if !matches!(scratch.symlink_metadata(), Err(e) if e.kind() == io::ErrorKind::NotFound) {
        return false;
    }
    visit(stage, 0, &slots, &scratch, &mut Vec::new()).is_ok()
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn collision_and_replacement_preserve_existing_snapshots() -> io::Result<()> {
        let root = env::temp_dir().join(format!("sf-objects-{}", std::process::id()));
        fs::create_dir(&root)?;
        let slot = index(&root)?.join("000");
        let tmp = root.join("scratch");
        let a = root.join("a.o");
        let b = root.join("b.obj");
        let c = root.join("c.o");
        fs::write(&a, b"aaa")?;
        fs::write(&b, b"aaa")?;
        fs::write(&c, b"aab")?;
        assert!(!intern(&a, &slot, &tmp, b"aaa")?);
        assert!(intern(&b, &slot, &tmp, b"aaa")?);
        assert!(!intern(&c, &slot, &tmp, b"aab")?);
        assert_eq!(fs::read(&slot)?, b"aab");
        assert_eq!(fs::read(&b)?, b"aaa");
        assert_eq!(fs::read(&c)?, b"aab");
        assert!(!tmp.exists());
        fs::remove_dir_all(root)
    }
}
