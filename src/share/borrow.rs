//! Opt-in, first use only on the audited stock compiler. Its old and new
//! session directories are distinct. In particular, invalidation unlinks
//! old names rather than truncating them. Do not extend this to an unknown
//! compiler, mutable work products or a published private directory.
use crate::storage::{file_info, local_ntfs, FileId};
use std::{
    ffi::{OsStr, OsString},
    fs::{self, File},
    io,
    os::windows::fs::{MetadataExt, OpenOptionsExt},
    path::{Path, PathBuf},
    process::Command,
};

const METADATA: [&str; 2] = ["dep-graph.bin", "query-cache.bin"];
const READ: u32 = 1;
const WRITE: u32 = 2;
const DELETE: u32 = 4;
const BACKUP: u32 = 0x0200_0000;
const NO_FOLLOW: u32 = 0x0020_0000;
const REPARSE: u32 = 0x400;

pub(super) fn supported(compiler: &OsStr) -> bool {
    if !matches!(
        Path::new(compiler).file_name().and_then(OsStr::to_str),
        Some("rustc" | "rustc.exe")
    ) {
        return false;
    }
    let Ok(version) = Command::new(compiler).arg("-vV").output() else {
        return false;
    };
    let Ok(text) = std::str::from_utf8(&version.stdout) else {
        return false;
    };
    version.status.success()
        && [
            "release: 1.100.1",
            "commit-hash: 20ddd01716a87c0fcf06ae4752d85a4abc15bcdf",
            "host: x86_64-pc-windows-msvc",
        ]
        .iter()
        .all(|&s| text.lines().any(|line| line == s))
}

fn require(ok: bool) -> io::Result<()> {
    if ok {
        Ok(())
    } else {
        Err(io::Error::other("unexpected incremental layout"))
    }
}

fn directory(path: &Path) -> io::Result<File> {
    let f = File::options()
        .read(true)
        .share_mode(READ | WRITE)
        .custom_flags(NO_FOLLOW | BACKUP)
        .open(path)?;
    let m = f.metadata()?;
    require(m.is_dir() && m.file_attributes() & REPARSE == 0)?;
    Ok(f)
}

// FILE_SHARE_DELETE lets rustc remove *its* aliases on a stale header
// or during GC. Read sharing alone turns normal invalidations into errors.
fn pin(path: &Path) -> io::Result<File> {
    let f = File::options()
        .read(true)
        .share_mode(READ | DELETE)
        .custom_flags(NO_FOLLOW)
        .open(path)?;
    let m = f.metadata()?;
    require(
        m.is_file()
            && m.file_attributes() & REPARSE == 0
            && !m.permissions().readonly()
            && m.len() > 0,
    )?;
    Ok(f)
}

fn digits(s: &str, len: usize) -> bool {
    s.len() == len
        && s.bytes()
            .all(|c| c.is_ascii_digit() || c.is_ascii_lowercase())
}

fn artifact(name: &OsStr) -> bool {
    let Some(name) = name.to_str() else {
        return false;
    };
    matches!(name, "work-products.bin" | "thin-lto-past-keys.bin")
        || name.split_once('.').is_some_and(|(stem, ext)| {
            digits(stem, 25) && matches!(ext, "o" | "asm.o" | "pre-lto.bc")
        })
}

fn lock_for(name: &str) -> Option<String> {
    let (stem, hash) = name.rsplit_once('-')?;
    let (time, nonce) = stem.strip_prefix("s-")?.split_once('-')?;
    (digits(time, 10)
        && digits(nonce, 7)
        && digits(hash, 25)
        && u32::from_str_radix(nonce, 36).is_ok())
    .then(|| format!("{stem}.lock"))
}

// Only accept one finalized session and its matching empty lock. On
// exit the old pair may still be pending removal by the filesystem.
fn session(dir: &Path, ignore: Option<(&str, &str)>) -> io::Result<(String, String)> {
    let mut new = None;
    let mut lock = None;
    for entry in fs::read_dir(dir)? {
        let entry = entry?;
        let name = entry
            .file_name()
            .into_string()
            .map_err(|_| io::Error::other("non-UTF8 session"))?;
        if ignore.is_some_and(|(s, l)| name == s || name == l) {
            continue;
        }
        let meta = entry.metadata()?;
        require(meta.file_attributes() & REPARSE == 0)?;
        if meta.is_dir() {
            require(new.replace(name).is_none())?;
        } else {
            require(meta.is_file() && meta.len() == 0 && lock.replace(name).is_none())?;
        }
    }
    let name = new.ok_or_else(|| io::Error::other("missing completed session"))?;
    let expected = lock_for(&name).ok_or_else(|| io::Error::other("invalid session name"))?;
    require(lock.as_ref() == Some(&expected))?;
    Ok((name, expected))
}

struct Stage(PathBuf);

impl Drop for Stage {
    fn drop(&mut self) {
        let _ = fs::remove_dir_all(&self.0);
    }
}

pub(super) struct Borrow {
    // Drop guard handles before removing the disposable tree.
    _pins: Vec<File>,
    stage: Stage,
    dest: PathBuf,
    krate: OsString,
    previous: (String, String),
    ids: [FileId; 2],
    pub(super) bytes: u64,
}

impl Borrow {
    pub(super) fn path(&self) -> &Path {
        &self.stage.0
    }

    pub(super) fn make(base: &Path, dest: &Path) -> io::Result<Self> {
        // The declaration order releases every deny-delete handle before
        // disposing of a partially populated stage on any error below.
        let stage;
        let mut pins = Vec::new();
        require(base.is_absolute() && base.parent() == dest.parent())?;
        let chain: Vec<_> = base
            .ancestors()
            .take_while(|p| p.file_name().is_some())
            .collect();
        for dir in chain.into_iter().rev() {
            pins.push(directory(dir)?);
        }
        require(pins.last().is_some_and(local_ntfs))?;
        let mut crates = fs::read_dir(base)?;
        let krate = crates
            .next()
            .ok_or_else(|| io::Error::other("missing donor"))??
            .file_name();
        require(crates.next().is_none())?;
        let dir = base.join(&krate);
        pins.push(directory(&dir)?);
        let previous = session(&dir, None)?;
        let source = dir.join(&previous.0);
        pins.push(directory(&source)?);
        stage = Stage(super::staging(dest)?);
        pins.push(directory(&stage.0)?);
        let root = stage.0.join(&krate);
        fs::create_dir(&root)?;
        pins.push(directory(&root)?);
        let target = root.join(&previous.0);
        fs::create_dir(&target)?;
        // Only hold this directory during population. rustc can remove
        // it as soon as it has created its own working session.
        let _target = directory(&target)?;
        File::create_new(root.join(&previous.1))?;
        let mut ids = [FileId::default(); 2];
        let mut bytes = 0_u64;
        for (i, file) in METADATA.iter().enumerate() {
            let from = source.join(file);
            let to = target.join(file);
            let input = pin(&from)?;
            let (id, size, _) = file_info(&input)?;
            fs::hard_link(&from, &to)?;
            let alias = pin(&to)?;
            require(file_info(&alias)?.0 == id && id != FileId::default())?;
            ids[i] = id;
            bytes = bytes
                .checked_add(size)
                .ok_or_else(|| io::Error::other("invalid metadata length"))?;
            pins.extend([input, alias]);
        }
        require(ids[0] != ids[1])?;
        for entry in fs::read_dir(&source)? {
            let entry = entry?;
            let name = entry.file_name();
            if METADATA.iter().any(|file| name == *file) {
                continue;
            }
            require(artifact(&name))?;
            let meta = entry.metadata()?;
            require(meta.is_file() && meta.file_attributes() & REPARSE == 0)?;
            let destination = target.join(name);
            if destination.extension() == Some(OsStr::new("o")) {
                fs::hard_link(entry.path(), destination)?;
            } else {
                // Bitcode can be overwritten in place. A copy must
                // create a new file, never truncate an existing alias.
                let mut input = pin(&entry.path())?;
                let mut output = File::create_new(destination)?;
                require(io::copy(&mut input, &mut output)? == meta.len())?;
            }
        }
        Ok(Self {
            _pins: pins,
            stage,
            dest: dest.to_owned(),
            krate,
            previous,
            ids,
            bytes,
        })
    }

    // Never publish the directory containing the borrowed names. Even a
    // successful compiler can report a failed final rename as just a note.
    // An interrupted wrapper leaves an unreferenced, never-reused stage.
    pub(super) fn publish(&self) -> io::Result<()> {
        let root = self.stage.0.join(&self.krate);
        let (name, lock) = session(&root, Some((&self.previous.0, &self.previous.1)))?;
        let fresh = root.join(&name);
        {
            let _fresh = directory(&fresh)?;
            for item in fs::read_dir(&fresh)? {
                let item = item?;
                let meta = item.metadata()?;
                let name = item.file_name();
                require(
                    meta.is_file()
                        && meta.file_attributes() & REPARSE == 0
                        && (artifact(&name) || METADATA.iter().any(|k| name == *k)),
                )?;
            }
            require(fresh.join("work-products.bin").is_file())?;
            for file in METADATA {
                let input = pin(&fresh.join(file))?;
                require(!self.ids.contains(&file_info(&input)?.0))?;
            }
        }
        let publish = self.stage.0.join("publish");
        fs::create_dir(&publish)?;
        let out = publish.join(&self.krate);
        fs::create_dir(&out)?;
        fs::rename(fresh, out.join(&name))?;
        fs::rename(root.join(&lock), out.join(&lock))?;
        fs::rename(publish, &self.dest)
    }
}
