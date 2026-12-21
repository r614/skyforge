//! Soft per-store quota for opt-in prepared histories. A claim survives a
//! killed wrapper because its rustc child can still be writing files.
use super::{fs, guard, io, Duration, Path};
use std::{path::PathBuf, time::SystemTime};

pub(crate) fn limit() -> Option<u64> {
    std::env::var("SKYFORGE_CACHE_MIB")
        .ok()?
        .parse::<u64>()
        .ok()?
        .checked_mul(1 << 20)
        .filter(|n| *n > 0)
}

pub(crate) struct Lease {
    claim: PathBuf,
    limit: u64,
    cold: bool,
}

fn directory(path: &Path) -> bool {
    path.symlink_metadata()
        .is_ok_and(|m| m.is_dir() && plain(&m))
}

fn plain(m: &fs::Metadata) -> bool {
    #[cfg(windows)]
    {
        use std::os::windows::fs::MetadataExt;
        if m.file_attributes() & 0x400 != 0 {
            return false;
        }
    }
    !m.is_symlink()
}

fn claim(path: &Path) -> io::Result<PathBuf> {
    let file = path.with_extension("managed-v1.claim");
    fs::File::create_new(&file)?;
    Ok(file)
}

impl Lease {
    pub(crate) fn claim(path: &Path, limit: u64) -> io::Result<Self> {
        let unit = path
            .parent()
            .ok_or_else(|| io::Error::other("missing unit"))?;
        if !directory(unit) || !unit.parent().is_some_and(directory) {
            return Err(io::Error::other("unexpected store layout"));
        }
        let cold = match path.symlink_metadata() {
            Ok(m) if m.is_dir() && plain(&m) => false,
            Err(e) if e.kind() == io::ErrorKind::NotFound => true,
            _ => return Err(io::Error::other("invalid history")),
        };
        Ok(Self {
            claim: claim(path)?,
            limit,
            cold,
        })
    }

    pub(crate) fn finish(&self) {
        if fs::remove_file(&self.claim).is_err() {
            return;
        }
        if let Some(root) = self.claim.parent().and_then(Path::parent) {
            let _ = collect(root, self.limit, self.cold);
        }
    }
}

fn hashed(name: &str, prefix: &str) -> bool {
    name.strip_prefix(prefix)
        .is_some_and(|s| s.len() == 16 && s.bytes().all(|b| b.is_ascii_hexdigit()))
}

// Rustc histories contain unit/session/file. Never descend into redirects
// or delete a directory that has an unexpected entry.
fn size(path: &Path, depth: usize) -> io::Result<u64> {
    let m = path.symlink_metadata()?;
    if !plain(&m) {
        return Err(io::Error::other("redirect"));
    }
    if m.is_file() && depth < 3 {
        return Ok(m.len());
    }
    if depth == 0 || !m.is_dir() {
        return Err(io::Error::other("unexpected entry"));
    }
    let mut sum = 0u64;
    for item in fs::read_dir(path)? {
        sum = sum.saturating_add(size(&item?.path(), depth - 1)?);
    }
    Ok(sum)
}

fn collect(root: &Path, limit: u64, cold: bool) -> io::Result<()> {
    let marker = root.join("managed-sweep");
    let stamp = marker.with_extension("lock");
    if stamp
        .symlink_metadata()
        .is_ok_and(|m| !plain(&m) || !m.is_file())
    {
        return Ok(());
    }
    let sweep = guard(&marker, true)?;
    if !cold
        && sweep
            .metadata()?
            .modified()?
            .elapsed()
            .is_ok_and(|age| age < Duration::from_secs(300))
    {
        return Ok(());
    }
    sweep.set_modified(SystemTime::now())?;
    let mut entries = vec![];
    let mut total = 0u64;
    for item in fs::read_dir(root)? {
        let unit = item?.path();
        if !unit
            .file_name()
            .and_then(|s| s.to_str())
            .is_some_and(|n| hashed(n, "unit-"))
            || !directory(&unit)
        {
            continue;
        }
        for item in fs::read_dir(unit)? {
            let path = item?.path();
            let Some(name) = path.file_name().and_then(|s| s.to_str()) else {
                continue;
            };
            let base = matches!(name, "base-cwd-v1" | super::PREVIOUS);
            if !base
                && !name
                    .strip_suffix(".managed-v1")
                    .is_some_and(|n| hashed(n, "tree-"))
            {
                continue;
            }
            let Ok(bytes) = size(&path, 3) else { continue };
            let modified = path.symlink_metadata()?.modified()?;
            total = total.saturating_add(bytes);
            entries.push((modified, path, bytes, base));
        }
    }
    entries.sort_unstable();
    for (modified, path, bytes, base) in entries {
        if total <= limit {
            break;
        }
        let mut remove = || {
            if directory(path.parent().unwrap())
                && path.symlink_metadata()?.modified()? == modified
                && size(&path, 3)? == bytes
            {
                fs::remove_dir_all(&path)?;
                total = total.saturating_sub(bytes);
            }
            Ok::<_, io::Error>(())
        };
        if base {
            if let Ok(_writer) = guard(&path.with_file_name("base-cwd-v1"), true) {
                let _ = remove();
            }
        } else if let Ok(file) = claim(&path) {
            let _ = remove();
            let _ = fs::remove_file(file);
        }
    }
    Ok(())
}

#[test]
fn protects_live_and_unmanaged_histories() {
    let root = std::env::temp_dir().join(format!("sf-quota-{}", std::process::id()));
    fs::create_dir(&root).unwrap();
    let unit = root.join("unit-0000000000000001");
    fs::create_dir(&unit).unwrap();
    let tree = unit.join("tree-0000000000000002.managed-v1");
    let other = unit.join("tree-0000000000000002.cwd-v1");
    let lease = Lease::claim(&tree, 1).unwrap();
    assert!(Lease::claim(&tree, 1).is_err());
    for path in [&tree, &other] {
        fs::create_dir(path).unwrap();
        fs::write(path.join("file"), "abcd").unwrap();
    }
    collect(&root, 1, true).unwrap();
    assert!(tree.exists());
    lease.finish();
    assert!(!tree.exists() && other.exists());
    fs::remove_dir_all(root).unwrap();
}
