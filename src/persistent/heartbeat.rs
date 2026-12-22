//! An idle ticket is usable only while its original host is alive. The
//! timestamp bounds a hung host. The open handle covers abrupt exits that
//! leave a fresh timestamp and an unclaimed ticket behind.
use std::{
    fs::{self, File},
    io,
    path::Path,
    time::Duration,
};

pub(super) const STALE: Duration = Duration::from_secs(5);

pub(super) fn create(path: &Path) -> io::Result<File> {
    let mut options = File::options();
    options.read(true).write(true).create_new(true);
    #[cfg(windows)]
    {
        use std::os::windows::fs::OpenOptionsExt;
        const FILE_FLAG_DELETE_ON_CLOSE: u32 = 0x0400_0000;
        options.custom_flags(FILE_FLAG_DELETE_ON_CLOSE);
    }
    let file = options.open(path)?;
    // A zero-length marker is still starting up. A racing reader must
    // never acquire its shared probe before the host owns the file.
    #[cfg(any(target_os = "linux", target_os = "macos"))]
    match crate::storage::try_lock(&file, true) {
        Ok(()) => file.set_len(1)?,
        // Without advisory locks retain the age check and ticket withdrawal.
        Err(e) if e.kind() == io::ErrorKind::Unsupported => file.set_len(2)?,
        Err(e) => return Err(e),
    }
    Ok(file)
}

pub(super) fn recent(path: &Path) -> bool {
    let Ok(meta) = fs::symlink_metadata(path) else {
        return false;
    };
    if !meta.is_file()
        || !meta
            .modified()
            .ok()
            .and_then(|t| t.elapsed().ok())
            .is_some_and(|age| age < STALE)
    {
        return false;
    }
    // Reader probes use a shared, nonblocking lock. Other probes against a
    // dead host cannot cause each other to see a false positive.
    #[cfg(any(target_os = "linux", target_os = "macos"))]
    return match meta.len() {
        1 => File::open(path)
            .and_then(|file| crate::storage::try_lock(&file, false))
            .is_err_and(|error| error.kind() == io::ErrorKind::WouldBlock),
        2 => true,
        _ => false,
    };
    #[cfg(not(any(target_os = "linux", target_os = "macos")))]
    true
}

#[cfg(all(test, any(windows, target_os = "linux", target_os = "macos")))]
mod tests {
    use super::*;
    use std::time::SystemTime;

    #[test]
    fn recent_heartbeat_requires_live_owner() {
        let path = std::env::temp_dir().join(format!(
            "skyforge-heartbeat-{:x}",
            crate::fingerprint((std::process::id(), SystemTime::now()))
        ));
        let owner = create(&path).unwrap();
        assert!(recent(&path));
        assert!(create(&path).is_err());
        owner
            .set_modified(SystemTime::now() - STALE - Duration::from_secs(2))
            .unwrap();
        assert!(!recent(&path));
        owner.set_modified(SystemTime::now()).unwrap();
        assert!(recent(&path));
        drop(owner);
        #[cfg(windows)]
        {
            assert!(!recent(&path));
            assert!(!path.exists());
        }
        #[cfg(unix)]
        {
            let reader = File::options().read(true).write(true).open(&path).unwrap();
            if reader.metadata().unwrap().len() == 1 {
                assert!(!recent(&path));
                crate::storage::try_lock(&reader, false).unwrap();
                assert!(!recent(&path), "another reader impersonated a host");
            }
            reader.set_len(0).unwrap();
            assert!(!recent(&path), "unpublished marker");
            reader.set_len(2).unwrap();
            assert!(recent(&path), "age-only fallback");
            fs::remove_file(path).unwrap();
        }
    }
}
