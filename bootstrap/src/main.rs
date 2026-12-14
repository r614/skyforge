#![forbid(unsafe_code)]
//! Offline bootstrap. The distributor pins one archive digest into this binary.
//! No PATH changes, downloads, or execution of archive contents.
use flate2::read::GzDecoder;
use sha2::{Digest, Sha256};
use std::{
    env,
    fs::{self, File},
    io::{self, BufReader, Read, Seek, SeekFrom, Write},
    path::{Path, PathBuf},
    process::ExitCode,
};

const MAGIC: &[u8; 8] = b"SKYFRG01";
const COMPLETE: &str = ".skyforge-installed";

fn invalid(msg: &str) -> io::Error {
    io::Error::new(io::ErrorKind::InvalidData, msg)
}

fn launcher(root: &Path) -> PathBuf {
    root.join("bin")
        .join(format!("cargo-skyforge{}", env::consts::EXE_SUFFIX))
}

fn default_root() -> io::Result<PathBuf> {
    let (key, base) = if cfg!(windows) {
        ("LOCALAPPDATA", "Skyforge")
    } else {
        ("HOME", ".skyforge")
    };
    env::var_os(key)
        .map(PathBuf::from)
        .filter(|path| path.is_absolute())
        .map(|path| path.join(base).join("toolchains"))
        .ok_or_else(|| invalid("missing absolute user directory, specify --root PATH"))
}

// The footer contains the tar.gz length as u64 little endian, followed by MAGIC.
fn payload(mut file: File) -> io::Result<impl Read> {
    let mut footer = [0; 16];
    let end = file.seek(SeekFrom::End(-16))?;
    file.read_exact(&mut footer)?;
    if &footer[8..] != MAGIC {
        return Err(invalid("no embedded toolchain, specify --archive PATH"));
    }
    let size = u64::from_le_bytes(footer[..8].try_into().unwrap());
    let start = end
        .checked_sub(size)
        .ok_or_else(|| invalid("invalid payload length"))?;
    file.seek(SeekFrom::Start(start))?;
    Ok(file.take(size))
}

// Hash and spool a single stream. Reopening a detached archive after hashing
// would let a concurrent replacement change the bytes passed to the decoder.
fn verified(root: &Path, mut source: impl Read, pin: &str) -> io::Result<File> {
    let mut archive = tempfile::tempfile_in(root)?;
    let mut hash = Sha256::new();
    let mut buf = vec![0; 64 * 1024];
    loop {
        let n = source.read(&mut buf)?;
        if n == 0 {
            break;
        }
        hash.update(&buf[..n]);
        archive.write_all(&buf[..n])?;
    }
    if format!("{:x}", hash.finalize()) != pin {
        return Err(invalid("toolchain archive SHA-256 mismatch"));
    }
    archive.rewind()?;
    Ok(archive)
}

fn safe_name(bytes: &[u8]) -> io::Result<&str> {
    let path = std::str::from_utf8(bytes).map_err(|_| invalid("expected UTF-8 file name"))?;
    for part in path.split('/') {
        if part.is_empty() || part.ends_with(['.', ' ']) || part.contains(['\\', ':', '\0']) {
            return Err(invalid("unsafe archive path"));
        }
    }
    Ok(path)
}

fn extract(archive: File, stage: &Path) -> io::Result<()> {
    let mut tar = tar::Archive::new(GzDecoder::new(BufReader::new(archive)));
    for entry in tar.entries()? {
        let mut entry = entry?;
        if !entry.header().entry_type().is_file() {
            return Err(invalid("only regular files are allowed in the bundle"));
        }
        let dest = stage.join(safe_name(&entry.path_bytes())?);
        fs::create_dir_all(dest.parent().unwrap())?;
        let mut file = File::create_new(dest)?;
        io::copy(&mut entry, &mut file)?;
        #[cfg(unix)]
        if entry.header().mode()? & 0o111 != 0 {
            use std::os::unix::fs::PermissionsExt;
            file.set_permissions(fs::Permissions::from_mode(0o755))?;
        }
        file.sync_all()?;
    }
    // Check the gzip trailer even when tar stopped at its end-of-archive marker.
    io::copy(&mut tar.into_inner(), &mut io::sink())?;
    if !launcher(stage).is_file() || !stage.join("skyforge-runtime").is_file() {
        return Err(invalid(
            "archive is missing the launcher or runtime manifest",
        ));
    }
    Ok(())
}

fn installed(dest: &Path, pin: &str) -> io::Result<bool> {
    match dest.symlink_metadata() {
        Err(e) if e.kind() == io::ErrorKind::NotFound => Ok(false),
        Ok(meta)
            if meta.is_dir()
                && launcher(dest).is_file()
                && dest.join("skyforge-runtime").is_file()
                && fs::read(dest.join(COMPLETE))? == pin.as_bytes() =>
        {
            Ok(true)
        }
        Err(e) => Err(e),
        _ => Err(invalid(
            "existing installation is incomplete, choose another --root",
        )),
    }
}

fn install(root: &Path, source: impl Read, pin: &str) -> io::Result<PathBuf> {
    if pin.len() != 64 || !pin.bytes().all(|b| b.is_ascii_hexdigit()) {
        return Err(invalid(
            "installer requires a build-time SKYFORGE_ARCHIVE_SHA256",
        ));
    }
    let pin = pin.to_ascii_lowercase();
    let dest = root.join(&pin);
    if installed(&dest, &pin)? {
        return Ok(dest);
    }
    fs::create_dir_all(root)?;
    let archive = verified(root, source, &pin)?;
    // Staging and publication must be on the same volume. Competing installers
    // can only see a complete directory, never another writer's partial state.
    let mut builder = tempfile::Builder::new();
    #[cfg(unix)]
    {
        use std::os::unix::fs::PermissionsExt;
        builder.permissions(fs::Permissions::from_mode(0o700));
    }
    let stage = builder.prefix(".skyforge-").tempdir_in(root)?;
    extract(archive, stage.path())?;
    {
        let mut file = File::create_new(stage.path().join(COMPLETE))?;
        file.write_all(pin.as_bytes())?;
        file.sync_all()?;
    }
    if let Err(e) = fs::rename(stage.path(), &dest) {
        if !installed(&dest, &pin)? {
            return Err(e);
        }
    }
    Ok(dest)
}

fn run() -> io::Result<()> {
    let mut root = None;
    let mut archive = None;
    let mut args = env::args_os().skip(1);
    const USAGE: &str = "skyforge-install [--root PATH] [--archive PATH]";
    while let Some(arg) = args.next() {
        let place = match arg.to_str() {
            Some("--root") if root.is_none() => &mut root,
            Some("--archive") if archive.is_none() => &mut archive,
            Some("--help" | "-h") => {
                println!("{USAGE}");
                return Ok(());
            }
            _ => return Err(invalid(USAGE)),
        };
        let value = args
            .next()
            .filter(|v| !v.is_empty())
            .ok_or_else(|| invalid(USAGE))?;
        *place = Some(PathBuf::from(value));
    }
    let root = match root {
        Some(path) => std::path::absolute(path)?,
        None => default_root()?,
    };
    let pin = option_env!("SKYFORGE_ARCHIVE_SHA256").unwrap_or("");
    let dest = match archive {
        Some(path) => install(&root, File::open(path)?, pin)?,
        None => install(&root, payload(File::open(env::current_exe()?)?)?, pin)?,
    };
    println!("Installed {}", dest.display());
    let direct = dest
        .join("bin")
        .join(format!("skyforge{}", env::consts::EXE_SUFFIX));
    let (command, args) = if direct.is_file() {
        (direct, "test --release")
    } else {
        (launcher(&dest), "skyforge test --release")
    };
    let command = command.to_string_lossy();
    if cfg!(windows) {
        println!("PowerShell\n& '{}' {args}", command.replace('\'', "''"));
    } else {
        println!("'{}' {args}", command.replace('\'', "'\\''"));
    }
    Ok(())
}

fn main() -> ExitCode {
    match run() {
        Ok(()) => ExitCode::SUCCESS,
        Err(e) => {
            eprintln!("skyforge-install: {e}");
            ExitCode::FAILURE
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use flate2::{write::GzEncoder, Compression};

    fn bundle() -> Vec<u8> {
        let mut archive = tar::Builder::new(GzEncoder::new(Vec::new(), Compression::fast()));
        for path in [launcher(Path::new("")), PathBuf::from("skyforge-runtime")] {
            let mut header = tar::Header::new_gnu();
            header.set_size(1);
            header.set_mode(0o755);
            header.set_cksum();
            archive.append_data(&mut header, path, &b"x"[..]).unwrap();
        }
        archive.into_inner().unwrap().finish().unwrap()
    }

    fn digest(bytes: &[u8]) -> String {
        format!("{:x}", Sha256::digest(bytes))
    }

    #[test]
    fn overlay_uses_only_the_archive_bytes() {
        let body = bundle();
        let mut file = tempfile::tempfile().unwrap();
        file.write_all(b"native executable").unwrap();
        file.write_all(&body).unwrap();
        file.write_all(&(body.len() as u64).to_le_bytes()).unwrap();
        file.write_all(MAGIC).unwrap();
        let mut read = Vec::new();
        payload(file).unwrap().read_to_end(&mut read).unwrap();
        assert_eq!(read, body);
    }

    #[test]
    fn concurrent_installers_publish_once() {
        let root = tempfile::tempdir().unwrap();
        let archive = bundle();
        let pin = digest(&archive);
        let barrier = std::sync::Barrier::new(4);
        std::thread::scope(|scope| {
            for _ in 0..4 {
                scope.spawn(|| {
                    barrier.wait();
                    let dest = install(root.path(), &archive[..], &pin).unwrap();
                    assert_eq!(dest, root.path().join(&pin));
                    assert_eq!(fs::read(launcher(&dest)).unwrap(), b"x");
                    assert_eq!(fs::read(dest.join(COMPLETE)).unwrap(), pin.as_bytes());
                });
            }
        });
        assert_eq!(root.path().read_dir().unwrap().count(), 1);
    }

    #[test]
    fn corrupted_input_cannot_publish() {
        let root = tempfile::tempdir().unwrap();
        let mut archive = bundle();
        let pin = digest(&archive);
        archive.pop();
        let err = install(root.path(), &archive[..], &pin).unwrap_err();
        assert!(err.to_string().contains("SHA-256"));
        // A malformed archive with a matching pin still cannot publish.
        assert!(install(root.path(), &archive[..], &digest(&archive)).is_err());
        assert_eq!(root.path().read_dir().unwrap().count(), 0);
    }

    #[test]
    fn existing_files_are_never_overwritten() {
        let root = tempfile::tempdir().unwrap();
        let archive = bundle();
        let pin = digest(&archive);
        let dest = root.path().join(&pin);
        fs::create_dir(&dest).unwrap();
        fs::write(dest.join("user"), "safe").unwrap();
        assert!(install(root.path(), &archive[..], &pin).is_err());
        assert_eq!(fs::read(dest.join("user")).unwrap(), b"safe");
    }

    #[test]
    fn unsafe_names_are_rejected() {
        for path in [
            "../escape",
            "a/../../b",
            "/root",
            "C:/foo",
            "a\\b",
            "foo:bar",
            "a/.. /b",
        ] {
            assert!(safe_name(path.as_bytes()).is_err(), "{path}");
        }
    }

    #[test]
    fn archive_links_are_rejected() {
        let root = tempfile::tempdir().unwrap();
        let mut tar = tar::Builder::new(GzEncoder::new(Vec::new(), Compression::fast()));
        let mut header = tar::Header::new_gnu();
        header.set_entry_type(tar::EntryType::Symlink);
        header.set_size(0);
        tar.append_link(&mut header, "bin", "../outside").unwrap();
        let bytes = tar.into_inner().unwrap().finish().unwrap();
        let err = install(root.path(), &bytes[..], &digest(&bytes)).unwrap_err();
        assert!(err.to_string().contains("regular files"));
        assert_eq!(root.path().read_dir().unwrap().count(), 0);
    }
}
