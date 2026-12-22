//! Only idle Cargo sessions are limited here. Compiler admission stays
//! with the coordinator. A full budget always permits a one-shot build.
use super::heartbeat;
use std::{
    ffi::OsStr,
    fs, io,
    path::Path,
    time::{Duration, Instant},
};

const MIB: u64 = 1024 * 1024;
const MAX_HOSTS: usize = 12;

// Budget one Cargo graph and two ordinary workers at the worker's 64 MiB
// private-memory ceiling. This is a sizing estimate, not an RSS limit.
// Keep the two-host fallback when there is no usable memory observation.
fn slots(allowance: Option<u64>, workers: usize, ceiling: usize) -> usize {
    let per_host = (1 + workers.clamp(2, 8)) as u64 * 64 * MIB;
    let available = allowance.map_or(2, |n| (n / per_host).min(MAX_HOSTS as u64) as usize);
    available.min(ceiling)
}

pub(super) fn limit() -> usize {
    let option = |name| crate::variable(name)?.to_str()?.parse().ok();
    slots(
        crate::pressure::session_allowance(),
        option("SKYFORGE_RUSTC_WORKERS").unwrap_or(2),
        option("SKYFORGE_SESSION_LIMIT").unwrap_or(MAX_HOSTS),
    )
}

// Reuse each host's lifetime marker. Concurrent first requests may all
// start, but hosts can independently break ties in a stable order before
// parking. No global counter, locks between hosts or orphaned slot files.
fn preceding(root: &Path, own: Option<&OsStr>, limit: usize) -> io::Result<usize> {
    let mut n = 0;
    if limit != 0 {
        for entry in fs::read_dir(root)?.flatten() {
            if entry.file_type().is_ok_and(|kind| kind.is_dir())
                && own.is_none_or(|name| entry.file_name().as_os_str() < name)
                && heartbeat::recent(&entry.path().join("alive"))
            {
                n += 1;
                if n == limit {
                    break;
                }
            }
        }
    }
    Ok(n)
}

pub(super) fn admission(root: &Path) -> io::Result<(usize, usize)> {
    let cap = limit();
    Ok((preceding(root, None, cap)?, cap))
}

#[derive(Default)]
pub(super) struct Idle {
    checked: Option<Instant>,
    cap: usize,
}

impl Idle {
    pub(super) fn keep(&mut self, dir: &Path) -> bool {
        if self
            .checked
            .is_some_and(|when| when.elapsed() < Duration::from_secs(2))
        {
            return self.cap != 0;
        }
        self.observe(dir, limit())
    }

    fn observe(&mut self, dir: &Path, cap: usize) -> bool {
        // A client may have won the last idle ticket while we were
        // retiring. Complete its build but do not park the host again.
        if self.checked.is_some() && self.cap == 0 {
            return false;
        }
        // New hosts do their own check. Only count peers again when the
        // budget contracts. Failed observations cannot interrupt a build.
        let keep = cap != 0
            && (self.checked.is_some() && cap >= self.cap
                || dir.parent().is_some_and(|root| {
                    preceding(root, dir.file_name(), cap).is_ok_and(|rank| rank < cap)
                }));
        self.cap = if keep { cap } else { 0 };
        self.checked = Some(Instant::now());
        keep
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn scales_with_headroom_and_caps_larger_worker_pools() {
        assert_eq!(slots(None, 2, MAX_HOSTS), 2);
        assert_eq!(slots(Some(0), 2, MAX_HOSTS), 0);
        assert_eq!(slots(Some(191 * MIB), 2, MAX_HOSTS), 0);
        assert_eq!(slots(Some(192 * MIB), 2, MAX_HOSTS), 1);
        assert_eq!(slots(Some(768 * MIB), 1, MAX_HOSTS), 4);
        assert_eq!(slots(Some(768 * MIB), 8, MAX_HOSTS), 1);
        assert_eq!(slots(Some(2048 * MIB), 2, MAX_HOSTS), 10);
        assert_eq!(slots(Some(2048 * MIB), 2, 2), 2);
        assert_eq!(slots(Some(u64::MAX), usize::MAX, usize::MAX), MAX_HOSTS);
        assert_eq!(slots(None, 2, 0), 0);
    }

    #[test]
    fn concurrent_hosts_agree_on_the_surviving_slots() {
        let root = std::env::temp_dir().join(format!("skyforge-idle-rank-{}", std::process::id()));
        fs::create_dir(&root).unwrap();
        let mut hosts = vec![];
        for name in ["d", "b", "a", "c"] {
            let path = root.join(name);
            fs::create_dir(&path).unwrap();
            hosts.push(heartbeat::create(&path.join("alive")).unwrap());
        }
        fs::create_dir(root.join("abandoned")).unwrap();
        fs::write(root.join("links.sfl"), b"").unwrap();
        assert_eq!(preceding(&root, None, 0).unwrap(), 0);
        assert_eq!(preceding(&root, None, 12).unwrap(), 4);
        for (rank, name) in ["a", "b", "c", "d"].iter().enumerate() {
            assert_eq!(
                preceding(&root, Some(OsStr::new(name)), 2).unwrap(),
                rank.min(2)
            );
        }
        let mut idle = Idle::default();
        let dir = root.join("d");
        assert!(idle.observe(&dir, 4));
        assert!(!idle.observe(&dir, 2));
        assert!(!idle.keep(&dir));
        assert!(!idle.observe(&dir, 4));
        let mut retained = Idle::default();
        let dir = root.join("a");
        assert!(retained.observe(&dir, 2));
        assert!(retained.observe(&dir, 1));
        assert!(!retained.observe(&dir, 0));
        assert!(!retained.keep(&dir));
        drop(hosts);
        fs::remove_dir_all(&root).unwrap();
    }
}
