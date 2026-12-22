//! Prepared-driver baselines only. No compiler opens this directory
//! directly: readers hold a shared guard until their private fork is done.
//! Keep the last two successful daily baselines under the same guard.
use super::{fork, fs, io, Path};
use std::time::Duration;
pub(super) mod cache;
mod similarity;

const PREVIOUS: &str = "base-cwd-v1-previous";

// This namespace is exclusive to the pinned 1.100.1 driver. Its old
// session is read-only: submit_pre_lto_module_to_llvm links green inputs,
// while execute_optimize_work_item writes dirty inputs into a fresh
// working directory. Revisit this invariant before changing the pin.
fn link_pinned(_guard: &fs::File) -> bool {
    #[cfg(windows)]
    {
        crate::storage::local_ntfs(_guard)
    }
    #[cfg(target_os = "linux")]
    {
        true
    }
}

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
    seed_with(base, private, similarity::current)
}

fn seed_with(
    base: &Path,
    private: &Path,
    sample: impl FnOnce() -> Option<similarity::Sketch>,
) -> &'static str {
    if private.is_dir() {
        return "private";
    }
    if let Ok(reader) = guard(base, false) {
        let previous = base.with_file_name(PREVIOUS);
        let mut choices = [base, previous.as_path()];
        if previous.is_dir()
            && base.is_dir()
            && similarity::prefer_previous(base, &previous, sample())
        {
            choices.swap(0, 1);
        }
        for candidate in choices {
            if candidate.symlink_metadata().is_ok_and(|m| m.is_dir())
                && fork(candidate, private, link_pinned(&reader)).is_ok()
            {
                return if candidate == base {
                    "baseline"
                } else {
                    "previous"
                };
            }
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
    publish_with(base, private, interval, similarity::current)
}

fn publish_with(
    base: &Path,
    private: &Path,
    interval: Duration,
    sample: impl FnOnce() -> Option<similarity::Sketch>,
) {
    if !due(base, interval) {
        return;
    }
    let Ok(publisher) = guard(base, true) else {
        return;
    };
    if !due(base, interval) {
        return;
    }
    // Cargo still owns the checkout's build lock. The pinned backend
    // can offer the finalized first session before the native link. All
    // other publishers wait for successful compiler exit.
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
    if !matches!(
        super::copy_snapshot(private, &new, 0, link_pinned(&publisher), &mut true),
        Ok(true)
    ) {
        let _ = fs::remove_dir_all(new);
        return;
    }
    if !super::objects::deduplicate(&new) {
        let _ = fs::remove_dir_all(&new);
        return;
    }
    if let Some(sketch) = sample() {
        sketch.save(&new);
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
    // Rotation only renames existing files. Never duplicate a third
    // generation or discard the previous snapshot on failed publication.
    if retired.is_dir() {
        let previous = base.with_file_name(PREVIOUS);
        let _ = fs::remove_dir_all(&previous);
        if fs::rename(&retired, previous).is_err() {
            let _ = fs::remove_dir_all(retired);
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn graph_frame(contents: &[u8]) -> Vec<u8> {
        let mut frame = super::super::PINNED_HEADER.to_vec();
        frame.extend_from_slice(&[0; 8]);
        frame.extend_from_slice(contents);
        frame.extend_from_slice(&[0; 24]);
        frame.extend_from_slice(b"rust-end-file");
        frame
    }

    // Simulate the compiler installing a fresh inode, never truncating
    // the old one in place. Another checkout may still own that data.
    fn install(path: &Path, contents: &[u8]) {
        if path.exists() {
            fs::remove_file(path).unwrap();
        }
        fs::write(path, graph_frame(contents)).unwrap();
    }

    #[test]
    fn refuse_torn_frames_before_a_pinned_fork() {
        let root = std::env::temp_dir().join(format!("sf-framing-{}", std::process::id()));
        let base = root.join("base");
        let files = base.join("crate/s-final");
        let private = root.join("tree");
        fs::create_dir_all(&files).unwrap();
        let graph = files.join("dep-graph.bin");
        install(&graph, b"unchanged");
        let bad = files.join("query-cache.bin");
        fs::write(&bad, graph_frame(b"no query footer")).unwrap();
        assert!(fork(&base, &private, true).is_err());
        assert!(!private.exists());
        fs::remove_file(&bad).unwrap();
        fs::write(&graph, b"truncated").unwrap();
        assert!(fork(&base, &private, true).is_err());
        assert!(!private.exists());
        // A stock compiler owns its own file format.
        fork(&base, &private, false).unwrap();
        fs::write(private.join("crate/s-final/dep-graph.bin"), b"stock").unwrap();
        assert_eq!(fs::read(graph).unwrap(), b"truncated");
        fs::remove_dir_all(root).unwrap();
    }

    #[test]
    fn cold_reader_selects_similar_snapshot_and_preserves_private_history() {
        let root = std::env::temp_dir().join(format!("sf-similarity-{}", std::process::id()));
        let base = root.join("base-cwd-v1");
        let private = root.join("tree-a");
        let graph = Path::new("crate/s-final/dep-graph.bin");
        fs::create_dir(&root).unwrap();
        fs::create_dir_all(private.join(graph.parent().unwrap())).unwrap();
        let publish_graph = |contents: &[u8]| {
            install(&private.join(graph), contents);
            publish_with(&base, &private, Duration::ZERO, || {
                similarity::Sketch::new(contents)
            });
        };
        publish_graph(b"old branch\nunchanged");
        publish_graph(b"new branch");
        let other = root.join("tree-b");
        assert_eq!(
            seed_with(&base, &other, || similarity::Sketch::new(
                b"old branch\nedit"
            )),
            "previous"
        );
        assert_eq!(
            fs::read(other.join(graph)).unwrap(),
            graph_frame(b"old branch\nunchanged")
        );
        assert_eq!(seed_with(&base, &other, || panic!()), "private");
        assert_eq!(seed_with(&base, &root.join("tree-c"), || None), "baseline");
        publish_graph(b"third");
        assert_eq!(
            fs::read(root.join(PREVIOUS).join(graph)).unwrap(),
            graph_frame(b"new branch")
        );
        fs::remove_dir_all(root).unwrap();
    }
    #[test]
    fn rolling_publication_retains_private_history_and_respects_readers() {
        let root = std::env::temp_dir().join(format!("sf-rolling-{}", std::process::id()));
        fs::create_dir(&root).unwrap();
        let private = root.join("tree-a");
        let base = root.join("base-cwd-v1");
        let graph = Path::new("crate/s-final/dep-graph.bin");
        fs::create_dir_all(private.join(graph.parent().unwrap())).unwrap();
        install(&private.join(graph), b"a");
        refresh(&base, &private);
        assert_eq!(seed(&base, &private), "private");
        install(&private.join(graph), b"b");
        refresh(&base, &private);
        assert_eq!(fs::read(base.join(graph)).unwrap(), graph_frame(b"a"));
        let reader = guard(&base, false).unwrap();
        assert!(guard(&base, true).is_err());
        publish(&base, &private, Duration::ZERO);
        let other = root.join("tree-b");
        assert_eq!(seed(&base, &other), "baseline");
        drop(reader);
        publish(&base, &private, Duration::ZERO);
        assert_eq!(fs::read(base.join(graph)).unwrap(), graph_frame(b"b"));
        assert_eq!(fs::read(other.join(graph)).unwrap(), graph_frame(b"a"));
        assert_eq!(fs::read(private.join(graph)).unwrap(), graph_frame(b"b"));
        fs::remove_dir_all(root).unwrap();
    }
}
