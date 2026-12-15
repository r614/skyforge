//! Opt-in, first use only on the audited stock compiler. Its old and new
//! session directories are distinct. In particular, invalidation unlinks
//! old names rather than truncating them. Only the versioned private
//! directory can retain green ThinLTO inputs across compiler sessions.
use crate::storage::{file_info, local_ntfs, FileId};
use std::{
    collections::BTreeMap,
    ffi::{OsStr, OsString},
    fs::{self, File},
    io::{self, Read},
    os::windows::fs::{MetadataExt, OpenOptionsExt},
    path::{Path, PathBuf},
    process::Command,
};

mod frame;

const METADATA: [&str; 2] = ["dep-graph.bin", "query-cache.bin"];
const READ: u32 = 1;
const WRITE: u32 = 2;
const DELETE: u32 = 4;
const BACKUP: u32 = 0x0200_0000;
const NO_FOLLOW: u32 = 0x0020_0000;
const REPARSE: u32 = 0x400;

// Do not infer the ThinLocal layout for other codegen modes. Only the
// ordinary Cargo spelling of the incremental argument is eligible.
pub(super) fn units(args: &[OsString]) -> Option<usize> {
    let mut incremental = 0;
    let mut count = None;
    let mut optimized = false;
    let mut separate = false;
    for arg in args {
        let a = arg.to_str()?;
        if a.starts_with('@')
            || a.starts_with("--codegen")
            || a.starts_with("-o")
            || a.starts_with("-C=")
            || a == "--"
        {
            return None;
        }
        let cg = if separate {
            separate = false;
            a
        } else if a == "-C" {
            separate = true;
            continue;
        } else if let Some(cg) = a.strip_prefix("-C") {
            cg
        } else {
            continue;
        };
        let (name, value) = cg.split_once('=').unwrap_or((cg, ""));
        if name.contains('_') {
            return None;
        }
        match name {
            "incremental" => incremental += 1,
            "opt-level" => optimized = matches!(value, "1" | "2" | "3" | "s" | "z"),
            "codegen-units" if count.is_none() => count = Some(value.parse::<usize>().ok()?),
            "codegen-units" | "save-temps" | "lto" | "linker" | "linker-plugin-lto" => return None,
            _ => {}
        }
    }
    (optimized && !separate && incremental == 1 && count.is_none_or(|n| (2..=4096).contains(&n)))
        .then_some(count.unwrap_or(0))
}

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

// Pinned rustc may still promote green queries after rejecting a damaged
// query-cache header. Refuse the entire candidate if one of its three
// serialized inputs lacks the pinned header or end marker. These checks
// detect obvious truncation and version mismatch, not arbitrary corruption.
fn serialized(path: &Path, name: &OsStr) -> io::Result<()> {
    const HEADER: &[u8] = b"RSIC\0\0\x1e1.100.1 (20ddd0171 2026-11-25)";
    let mut input = pin(path)?;
    let mut header = [0; HEADER.len()];
    input.read_exact(&mut header)?;
    require(header.as_slice() == HEADER)?;
    let start = HEADER.len() as u64;
    if name == "dep-graph.bin" {
        require(frame::graph(input, start)?)
    } else {
        require(frame::valid(input, start, name == "query-cache.bin")?)
    }
}

// rustc's work-product list does not include the separate bitcode files.
// An incomplete set can fail late in codegen, and malformed key lines
// can panic the LLVM backend. Accept only the audited ThinLocal layout.
// This is a structural check. The compiler still validates the inputs.
fn inventory(dir: &Path) -> io::Result<()> {
    let mut keys = String::new();
    const MAX: u64 = 1024 * 1024;
    pin(&dir.join("thin-lto-past-keys.bin"))?
        .take(MAX + 1)
        .read_to_string(&mut keys)?;
    require(keys.len() as u64 <= MAX && keys.ends_with('\n'))?;
    let mut units = BTreeMap::new();
    for line in keys.lines() {
        let (name, key) = line
            .split_once(' ')
            .ok_or_else(|| io::Error::other("invalid ThinLTO key"))?;
        require(
            digits(name, 25)
                && key.len() == 40
                && key.bytes().all(|c| c.is_ascii_hexdigit())
                && units.len() < 4096
                && units.insert(name, 0_u8).is_none(),
        )?;
    }
    let mut work = false;
    for entry in fs::read_dir(dir)? {
        let entry = entry?;
        let meta = entry.metadata()?;
        let name = entry.file_name();
        require(meta.is_file() && meta.len() > 0 && meta.file_attributes() & REPARSE == 0)?;
        if name == "thin-lto-past-keys.bin" {
            continue;
        }
        if METADATA.iter().any(|file| name == *file) || name == "work-products.bin" {
            serialized(&entry.path(), &name)?;
            work |= name == "work-products.bin";
            continue;
        }
        let (stem, ext) = name
            .to_str()
            .and_then(|n| n.split_once('.'))
            .ok_or_else(|| io::Error::other("invalid codegen unit"))?;
        let flags = units
            .get_mut(stem)
            .ok_or_else(|| io::Error::other("unexpected codegen unit"))?;
        *flags |= match ext {
            "o" => 1,
            "pre-lto.bc" => 2,
            "asm.o" => 4,
            _ => return Err(io::Error::other("unrecognized work product")),
        };
    }
    require(work && !units.is_empty() && units.values().all(|v| v & 3 == 3))
}

fn alias(from: &Path, to: &Path, pins: &mut Vec<File>) -> io::Result<(FileId, u64)> {
    let input = pin(from)?;
    let (id, size, _) = file_info(&input)?;
    fs::hard_link(from, to)?;
    let link = pin(to)?;
    require(file_info(&link)?.0 == id && id != FileId::default())?;
    pins.push(input);
    Ok((id, size))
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
    copied: u64,
    bitcode: u64,
    links: usize,
}

impl Borrow {
    pub(super) fn path(&self) -> &Path {
        &self.stage.0
    }

    pub(super) fn trace(&self) {
        eprintln!(
            "skyforge: measurements seed_copied_bytes={} seed_bitcode_bytes={} seed_bitcode_links={}",
            self.copied, self.bitcode, self.links
        );
    }

    pub(super) fn make(base: &Path, dest: &Path, thin: bool) -> io::Result<Self> {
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
            let (id, size) = alias(&from, &to, &mut pins)?;
            ids[i] = id;
            bytes = bytes
                .checked_add(size)
                .ok_or_else(|| io::Error::other("invalid metadata length"))?;
        }
        require(ids[0] != ids[1])?;
        let mut copied = 0_u64;
        let mut bitcode = 0_u64;
        let mut links = 0;
        for (index, entry) in fs::read_dir(&source)?.enumerate() {
            require(index < 8192)?;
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
                let (id, _) = alias(&entry.path(), &destination, &mut pins)?;
                require(!ids.contains(&id))?;
            } else if thin && destination.extension() == Some(OsStr::new("bc")) {
                // Red CGUs write a new path. Green CGUs can link to
                // this input. The pinned compiler never writes it.
                let (id, size) = alias(&entry.path(), &destination, &mut pins)?;
                require(!ids.contains(&id))?;
                bitcode = bitcode
                    .checked_add(size)
                    .ok_or_else(|| io::Error::other("invalid bitcode size"))?;
                links += 1;
            } else {
                // Other compilers may overwrite bitcode in place.
                let mut input = pin(&entry.path())?;
                let mut output = File::create_new(destination)?;
                require(io::copy(&mut input, &mut output)? == meta.len())?;
                copied = copied
                    .checked_add(meta.len())
                    .ok_or_else(|| io::Error::other("invalid copy size"))?;
            }
        }
        inventory(&target)?;
        Ok(Self {
            _pins: pins,
            stage,
            dest: dest.to_owned(),
            krate,
            previous,
            ids,
            bytes,
            copied,
            bitcode,
            links,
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
            inventory(&fresh)?;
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

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn qualify_one_optimized_incremental_layout() {
        let parse = |extra: &[&str]| {
            let args = ["-C", "incremental=here", "-Copt-level=3"]
                .iter()
                .chain(extra)
                .map(OsString::from)
                .collect::<Vec<_>>();
            units(&args)
        };
        assert_eq!(parse(&[]), Some(0));
        assert_eq!(parse(&["-Ccodegen-units=32"]), Some(32));
        assert_eq!(parse(&["-C", "codegen-units=16"]), Some(16));
        for args in [
            &["-Ccodegen-units=1"][..],
            &["-Ccodegen-units=0"],
            &["-Ccodegen-units=32", "-Ccodegen-units=16"],
            &["-Copt-level=0"],
            &["-C", "incremental=elsewhere"],
            &["-Cincremental=elsewhere"],
            &["@arguments"],
            &["--codegen=save-temps"],
            &["-C", "save_temps"],
            &["-Clto"],
            &["-C=linker=custom"],
            &["-ooutput"],
        ] {
            assert_eq!(parse(args), None, "{args:?}");
        }
    }
}
