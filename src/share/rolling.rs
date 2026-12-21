//! Prepared-driver baselines only. No compiler opens this directory
//! directly: readers hold a shared guard until their private fork is done.
//! Keep exactly one baseline and replace it at most once per day.
use super::{fork, fs, io, Path};
use std::time::Duration;
pub(super) mod cache;

#[cfg(windows)]
fn guard(base: &Path, publish: bool) -> io::Result<fs::File> {
    use std::os::windows::fs::OpenOptionsExt;
    // FILE_SHARE_READ for readers; exclusive for publication.
    fs::File::options()
        .read(true)
        .write(publish)
        .create(publish)
        .share_mode(if publish { 0 } else { 1 })
        .open(base.with_extension("lock"))
}

#[cfg(target_os = "linux")]
#[allow(unsafe_code)]
fn guard(base: &Path, publish: bool) -> io::Result<fs::File> {
    use std::os::fd::AsRawFd;
    unsafe extern "C" {
        fn flock(fd: i32, operation: i32) -> i32;
    }
    let lock = fs::File::options()
        .read(true)
        .write(publish)
        .create(publish)
        .open(base.with_extension("lock"))?;
    // SAFETY: the descriptor is live. LOCK_NB | (LOCK_EX or LOCK_SH).
    if unsafe { flock(lock.as_raw_fd(), 4 | if publish { 2 } else { 1 }) } != 0 {
        return Err(io::Error::last_os_error());
    }
    Ok(lock)
}

pub(super) fn seed(base: &Path, private: &Path) -> &'static str {
    if private.is_dir() {
        return "private";
    }
    if let Ok(_reader) = guard(base, false) {
        if base.is_dir() && fork(base, private).is_ok() {
            return "baseline";
        }
    }
    "producer"
}

fn due(base: &Path, interval: Duration) -> bool {
    match base.symlink_metadata() {
        Ok(m) => {
            m.is_dir()
                && m.modified()
                    .ok()
                    .and_then(|t| t.elapsed().ok())
                    .is_some_and(|age| age >= interval)
        }
        Err(e) => e.kind() == io::ErrorKind::NotFound,
    }
}

pub(super) fn refresh(base: &Path, private: &Path) {
    publish(base, private, Duration::from_secs(86400));
}

fn publish(base: &Path, private: &Path, interval: Duration) {
    if !due(base, interval) {
        return;
    }
    let Ok(_publisher) = guard(base, true) else {
        return;
    };
    if !due(base, interval) {
        return;
    }
    // Cargo still owns the checkout's build lock. Copy only after rustc
    // exits successfully, retaining the producer's own warm lineage.
    let new = base.with_file_name("base-cwd-v1-new-working");
    let retired = base.with_file_name("base-cwd-v1-old-working");
    if retired.is_dir() && !base.exists() {
        let _ = fs::rename(&retired, base);
    }
    for path in [&retired, &new] {
        if path.is_dir() && fs::remove_dir_all(path).is_err() {
            return;
        }
    }
    if fs::create_dir(&new).is_err() {
        return;
    }
    if !matches!(super::copy_snapshot(private, &new, 0, &mut true), Ok(true)) {
        let _ = fs::remove_dir_all(new);
        return;
    }
    if base.exists() && fs::rename(base, &retired).is_err() {
        let _ = fs::remove_dir_all(new);
        return;
    }
    if fs::rename(&new, base).is_err() {
        let _ = fs::rename(retired, base);
        let _ = fs::remove_dir_all(new);
        return;
    }
    let _ = fs::remove_dir_all(retired);
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn rolling_publication_retains_private_history_and_respects_readers() {
        let root = std::env::temp_dir().join(format!("sf-rolling-{}", std::process::id()));
        fs::create_dir(&root).unwrap();
        let private = root.join("tree-a");
        let base = root.join("base-cwd-v1");
        let graph = Path::new("crate/s-final/dep-graph.bin");
        fs::create_dir_all(private.join(graph.parent().unwrap())).unwrap();
        fs::write(private.join(graph), b"a").unwrap();
        refresh(&base, &private);
        assert_eq!(seed(&base, &private), "private");
        fs::write(private.join(graph), b"b").unwrap();
        refresh(&base, &private);
        assert_eq!(fs::read(base.join(graph)).unwrap(), b"a");
        let reader = guard(&base, false).unwrap();
        assert!(guard(&base, true).is_err());
        publish(&base, &private, Duration::ZERO);
        let other = root.join("tree-b");
        assert_eq!(seed(&base, &other), "baseline");
        drop(reader);
        publish(&base, &private, Duration::ZERO);
        assert_eq!(fs::read(base.join(graph)).unwrap(), b"b");
        assert_eq!(fs::read(other.join(graph)).unwrap(), b"a");
        assert_eq!(fs::read(private.join(graph)).unwrap(), b"b");
        fs::remove_dir_all(root).unwrap();
    }
}
