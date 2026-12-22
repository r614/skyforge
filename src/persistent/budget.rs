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
const UNIT: u64 = 64 * MIB;

fn option(name: &str) -> Option<usize> {
    crate::variable(name)?.to_str()?.parse().ok()
}

pub(super) fn workers() -> usize {
    // On glibc Linux the matching Cargo executor caps the automatic
    // pool even when a project requests more jobs than available CPUs.
    // Count at least one compiler even if retention is disabled.
    if cfg!(all(target_os = "linux", target_env = "gnu")) {
        option("SKYFORGE_RUSTC_WORKERS").map_or_else(
            || {
                if std::thread::available_parallelism().is_ok_and(|n| n.get() <= 2) {
                    1
                } else {
                    2
                }
            },
            |n| n.clamp(1, 8),
        )
    } else {
        option("SKYFORGE_RUSTC_WORKERS").unwrap_or(2).clamp(2, 8)
    }
}

// Each graph and each possible idle compiler costs one 64 MiB unit.
// This sizes the idle pool. It is not a limit on an active build's RSS.
#[derive(Clone, Copy)]
struct Budget {
    units: usize,
    ceiling: usize,
}

impl Budget {
    fn new(allowance: Option<u64>, ceiling: usize) -> Self {
        Self {
            units: allowance.map_or(usize::MAX, |n| {
                (n / UNIT).min((9 * MAX_HOSTS) as u64) as usize
            }),
            ceiling: ceiling.min(if allowance.is_some() { MAX_HOSTS } else { 2 }),
        }
    }

    fn current() -> Self {
        Self::new(
            crate::pressure::session_allowance(),
            option("SKYFORGE_SESSION_LIMIT").unwrap_or(MAX_HOSTS),
        )
    }

    fn slots(self, workers: usize) -> usize {
        self.ceiling.min(self.units / (1 + workers))
    }

    // Concurrent first requests may all start. Before parking, break
    // ties by directory name. Only admission and a shrinking budget
    // need a directory scan. No counters or locks between hosts.
    fn preceding(
        mut self,
        root: &Path,
        own: Option<&OsStr>,
        workers: usize,
    ) -> io::Result<(usize, usize)> {
        let mut count = 0;
        if self.slots(workers) > 0 {
            for entry in fs::read_dir(root)?.flatten() {
                if own.is_some_and(|name| entry.file_name().as_os_str() >= name)
                    || !entry.file_type().is_ok_and(|kind| kind.is_dir())
                {
                    continue;
                }
                let Some(peer) =
                    heartbeat::reservation(&entry.path().join("alive"), workers.max(2))
                else {
                    continue;
                };
                count += 1;
                self.units = self.units.saturating_sub(1 + peer);
                self.ceiling -= 1;
                if self.slots(workers) == 0 {
                    break;
                }
            }
        }
        Ok((count, count + self.slots(workers)))
    }
}

pub(super) fn admission(root: &Path) -> io::Result<(usize, usize)> {
    Budget::current().preceding(root, None, workers())
}

pub(super) struct Idle {
    workers: usize,
    checked: Option<(Instant, Budget)>,
    retired: bool,
}

impl Idle {
    pub(super) fn new(workers: usize) -> Self {
        Self {
            workers,
            checked: None,
            retired: false,
        }
    }

    pub(super) fn keep(&mut self, dir: &Path) -> bool {
        if self
            .checked
            .is_some_and(|(when, _)| when.elapsed() < Duration::from_secs(2))
        {
            return !self.retired;
        }
        self.observe(dir, Budget::current())
    }

    fn observe(&mut self, dir: &Path, budget: Budget) -> bool {
        // A client may have won the last idle ticket while we were
        // retiring. Complete its build but do not park the host again.
        if self.retired {
            return false;
        }
        let stable = self
            .checked
            .is_some_and(|(_, old)| budget.ceiling >= old.ceiling && budget.units >= old.units);
        let keep = stable
            || dir.parent().is_some_and(|root| {
                budget
                    .preceding(root, dir.file_name(), self.workers)
                    .is_ok_and(|(rank, cap)| rank < cap)
            });
        self.retired = !keep;
        self.checked = Some((Instant::now(), budget));
        keep
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn slots(allowance: Option<u64>, workers: usize, ceiling: usize) -> usize {
        Budget::new(allowance, ceiling).slots(workers.clamp(1, 8))
    }

    #[test]
    fn scales_with_headroom_and_caps_larger_worker_pools() {
        assert_eq!(slots(None, 2, MAX_HOSTS), 2);
        assert_eq!(slots(Some(0), 2, MAX_HOSTS), 0);
        assert_eq!(slots(Some(191 * MIB), 2, MAX_HOSTS), 0);
        assert_eq!(slots(Some(192 * MIB), 2, MAX_HOSTS), 1);
        assert_eq!(slots(Some(127 * MIB), 1, MAX_HOSTS), 0);
        assert_eq!(slots(Some(128 * MIB), 1, MAX_HOSTS), 1);
        assert_eq!(slots(Some(768 * MIB), 1, MAX_HOSTS), 6);
        assert_eq!(slots(Some(768 * MIB), 8, MAX_HOSTS), 1);
        assert_eq!(slots(Some(2048 * MIB), 2, MAX_HOSTS), 10);
        assert_eq!(slots(Some(2048 * MIB), 2, 2), 2);
        assert_eq!(slots(Some(u64::MAX), usize::MAX, usize::MAX), MAX_HOSTS);
        assert_eq!(slots(None, 2, 0), 0);
    }

    #[cfg(all(target_os = "linux", target_env = "gnu"))]
    #[test]
    fn charge_each_host_for_its_own_worker_pool() {
        let root = std::env::temp_dir().join(format!("skyforge-idle-cost-{}", std::process::id()));
        fs::create_dir(&root).unwrap();
        let dir = root.join("a");
        fs::create_dir(&dir).unwrap();
        let alive = dir.join("alive");
        let owner = heartbeat::create(&alive, 1).unwrap();
        let budget = |n| Budget::new(Some(n * UNIT), MAX_HOSTS);
        // A 256 MiB allowance fits two one-worker hosts, or just
        // the first when a second host needs two workers.
        assert_eq!(budget(4).preceding(&root, None, 1).unwrap(), (1, 2));
        assert_eq!(budget(4).preceding(&root, None, 2).unwrap(), (1, 1));
        let mut idle = Idle::new(1);
        assert!(idle.observe(&root.join("b"), budget(4)));
        assert!(!idle.observe(&root.join("b"), budget(3)));
        drop(owner);
        fs::remove_file(&alive).unwrap();
        let large = heartbeat::create(&alive, 8).unwrap();
        assert_eq!(budget(10).preceding(&root, None, 1).unwrap(), (1, 1));
        assert_eq!(budget(11).preceding(&root, None, 1).unwrap(), (1, 2));
        drop(large);
        fs::remove_file(&alive).unwrap();
        let legacy = heartbeat::create(&alive, 0).unwrap();
        assert_eq!(budget(4).preceding(&root, None, 1).unwrap(), (1, 1));
        drop(legacy);
        fs::remove_dir_all(&root).unwrap();
    }

    #[test]
    fn concurrent_hosts_agree_on_the_surviving_slots() {
        let root = std::env::temp_dir().join(format!("skyforge-idle-rank-{}", std::process::id()));
        fs::create_dir(&root).unwrap();
        let mut hosts = vec![];
        for name in ["d", "b", "a", "c"] {
            let path = root.join(name);
            fs::create_dir(&path).unwrap();
            hosts.push(heartbeat::create(&path.join("alive"), 2).unwrap());
        }
        fs::create_dir(root.join("abandoned")).unwrap();
        fs::write(root.join("links.sfl"), b"").unwrap();
        let preceding = |root: &Path, own: Option<&OsStr>, cap| {
            Budget::new(Some(4096 * MIB), cap)
                .preceding(root, own, 2)
                .map(|(rank, _)| rank)
        };
        assert_eq!(preceding(&root, None, 0).unwrap(), 0);
        assert_eq!(preceding(&root, None, 12).unwrap(), 4);
        for (rank, name) in ["a", "b", "c", "d"].iter().enumerate() {
            assert_eq!(
                preceding(&root, Some(OsStr::new(name)), 2).unwrap(),
                rank.min(2)
            );
        }
        let cap = |n| Budget::new(Some(4096 * MIB), n);
        let mut idle = Idle::new(2);
        let dir = root.join("d");
        assert!(idle.observe(&dir, cap(4)));
        assert!(!idle.observe(&dir, cap(2)));
        assert!(!idle.keep(&dir));
        assert!(!idle.observe(&dir, cap(4)));
        let mut retained = Idle::new(2);
        let dir = root.join("a");
        assert!(retained.observe(&dir, cap(2)));
        assert!(retained.observe(&dir, cap(1)));
        assert!(!retained.observe(&dir, cap(0)));
        assert!(!retained.keep(&dir));
        drop(hosts);
        fs::remove_dir_all(&root).unwrap();
    }
}
