//! Optional host-wide admission feedback. Never revoke a running lease.
use std::time::{Duration, Instant};

const PERIOD: Duration = Duration::from_millis(500);

#[cfg(windows)]
use crate::resources::system;

#[cfg(target_os = "linux")]
fn system() -> Option<(u64, u64, u64, u64)> {
    let (total, idle, ram, available) = parse(
        &std::fs::read_to_string("/proc/stat").ok()?,
        &std::fs::read_to_string("/proc/meminfo").ok()?,
    )?;
    let mount = std::path::Path::new("/sys/fs/cgroup");
    let host = (ram.checked_mul(1024)?, available.checked_mul(1024)?);
    let (ram, available) = std::fs::read_to_string("/proc/self/cgroup")
        .ok()
        .and_then(|text| cgroup_memory(mount, &text, host))
        .unwrap_or(host);
    Some((total, idle, ram, available))
}

// A parent cgroup may be tighter than a leaf with memory.max=max.
// Read only the broker's own v2 hierarchy. Non-standard mounts and v1
// continue to use host telemetry. Keep the lowest headroom percentage.
#[cfg(any(target_os = "linux", test))]
fn cgroup_memory(
    mount: &std::path::Path,
    membership: &str,
    mut headroom: (u64, u64),
) -> Option<(u64, u64)> {
    use std::{fs, path::Component};
    let path = membership.lines().find_map(|s| s.strip_prefix("0::/"))?;
    let mut leaf = mount.to_owned();
    for part in std::path::Path::new(path).components() {
        let Component::Normal(name) = part else {
            return None;
        };
        leaf.push(name);
    }
    for dir in leaf.ancestors().take_while(|p| p.starts_with(mount)) {
        let read = |key: &str| {
            fs::read_to_string(dir.join(key))
                .ok()?
                .trim()
                .parse::<u64>()
                .ok()
        };
        let Some(limit) = read("memory.max") else {
            continue;
        };
        let Some(used) = read("memory.current") else {
            continue;
        };
        // Approximate reclaimable file cache without discounting anonymous memory.
        let reclaim = fs::read_to_string(dir.join("memory.stat"))
            .ok()
            .and_then(|s| {
                s.lines()
                    .find_map(|l| l.strip_prefix("inactive_file ")?.parse::<u64>().ok())
            })
            .unwrap_or(0);
        let free = limit.saturating_sub(used.saturating_sub(reclaim));
        if limit > 0
            && u128::from(free) * u128::from(headroom.0)
                < u128::from(headroom.1) * u128::from(limit)
        {
            headroom = (limit, free);
        }
    }
    Some(headroom)
}

#[cfg(any(target_os = "linux", test))]
fn parse(stat: &str, mem: &str) -> Option<(u64, u64, u64, u64)> {
    let mut fields = stat
        .lines()
        .next()?
        .strip_prefix("cpu ")?
        .split_whitespace();
    let mut ticks = [0u64; 8];
    // Guest time is already included in user and nice.
    for tick in &mut ticks {
        *tick = fields.next()?.parse().ok()?;
    }
    let total = ticks.into_iter().try_fold(0u64, u64::checked_add)?;
    let kb = |key: &str| {
        mem.lines()
            .find_map(|l| l.strip_prefix(key))?
            .split_whitespace()
            .next()?
            .parse::<u64>()
            .ok()
    };
    Some((
        total,
        ticks[3].checked_add(ticks[4])?,
        kb("MemTotal:")?,
        kb("MemAvailable:")?,
    ))
}

#[cfg(not(any(windows, target_os = "linux")))]
fn system() -> Option<(u64, u64, u64, u64)> {
    None
}

fn percent(part: u64, total: u64) -> Option<u64> {
    if total == 0 || part > total {
        return None;
    }
    Some((u128::from(part) * 100 / u128::from(total)) as u64)
}

pub struct Budget {
    costs: Option<Costs>,
    ram: u64,
    ceiling: (usize, usize),
    pub jobs: usize,
    pub links: usize,
    next: Option<Instant>,
    previous: Option<(u64, u64)>,
    busy: bool,
    cpu: Option<u64>,
    available: Option<u64>,
}

struct Costs {
    entries: std::collections::HashMap<u64, (u64, u64)>,
    cores: u64,
}

impl Costs {
    fn record(&mut self, id: u64, raw: [u8; 16]) {
        let memory = u64::from_be_bytes(raw[..8].try_into().unwrap());
        let cpu = u64::from_be_bytes(raw[8..].try_into().unwrap());
        if id == 0 || memory == 0 {
            return;
        }
        // Keep only the most recent successful direct child for each crate.
        // A full generation expires together, with no persistent storage.
        if self.entries.len() >= 256 && !self.entries.contains_key(&id) {
            self.entries.clear();
        }
        self.entries.insert(id, (memory, cpu.min(self.cores * 100)));
    }

    fn extra(&self, id: u64, ram: u64, jobs: usize) -> usize {
        let Some(&(bytes, cpu)) = self.entries.get(&id) else {
            return 0;
        };
        let memory_slots = bytes.saturating_mul(jobs as u64).div_ceil(ram.max(1));
        let cpu_slots = cpu.saturating_mul(jobs as u64).div_ceil(self.cores * 100);
        memory_slots.max(cpu_slots).clamp(1, jobs as u64) as usize - 1
    }
}

impl Budget {
    pub fn new(jobs: usize, links: usize, adaptive: bool) -> Self {
        Self {
            costs: None,
            ram: 0,
            ceiling: (jobs, links),
            jobs,
            links,
            next: adaptive.then(Instant::now),
            previous: None,
            busy: false,
            cpu: None,
            available: None,
        }
    }

    pub fn enable_costs(&mut self) {
        if self.next.is_some() {
            self.costs = Some(Costs {
                entries: Default::default(),
                cores: std::thread::available_parallelism().map_or(1, |n| n.get() as u64),
            });
        }
    }

    pub fn record(&mut self, id: u64, sample: [u8; 16]) {
        if let Some(c) = &mut self.costs {
            c.record(id, sample);
        }
    }

    pub fn slots(&self, running: impl Iterator<Item = u64>) -> usize {
        if let Some(c) = &self.costs {
            if self.ram > 0 {
                return running
                    .fold(self.jobs, |slots, id| {
                        slots.saturating_sub(c.extra(id, self.ram, self.ceiling.0))
                    })
                    .max(1);
            }
        }
        self.jobs
    }

    pub fn timeout(&self, idle: Duration) -> Duration {
        self.next.map_or(idle, |t| {
            idle.min(t.saturating_duration_since(Instant::now()))
        })
    }

    pub fn refresh(&mut self) {
        if self.next.is_some_and(|t| Instant::now() >= t) {
            self.observe(system());
            self.next = Some(Instant::now() + PERIOD);
        }
    }

    fn observe(&mut self, sample: Option<(u64, u64, u64, u64)>) {
        let (max, links) = self.ceiling;
        let Some((total, idle, ram, free)) =
            sample.and_then(|(t, i, m, f)| Some((t, i, m, percent(f, m)?)))
        else {
            let costs = self.costs.take();
            *self = Self::new(max, links, true);
            self.costs = costs;
            return;
        };
        self.ram = ram;
        self.available = Some(free);
        self.cpu = self.previous.replace((total, idle)).and_then(|(t, i)| {
            let elapsed = total.checked_sub(t)?;
            percent(elapsed.checked_sub(idle.checked_sub(i)?)?, elapsed)
        });
        // Back off immediately for memory, but require two consecutive
        // saturated CPU intervals. Leave a dead band to avoid oscillation.
        let saturated = self.cpu.is_some_and(|v| v >= 95);
        if free < 5 {
            self.jobs = 1;
        } else if free < 10 {
            self.jobs = self.jobs.min(max.div_ceil(2));
        } else if saturated && self.busy && self.jobs > max.div_ceil(2) {
            self.jobs -= 1;
        } else if free >= 15 && self.cpu.is_none_or(|v| v < 85) {
            self.jobs = (self.jobs + 1).min(max);
        }
        self.busy = saturated && !self.busy;
        self.links = if free < 10 { 1 } else { links.min(self.jobs) };
    }

    pub fn status(&self) -> String {
        if self.next.is_none() {
            return String::new();
        }
        let value = |n: Option<u64>| n.map_or_else(|| "unknown".to_owned(), |n| n.to_string());
        let mut output = format!(
            " adaptive=1 effective_jobs={} effective_link_jobs={} cpu_pct={} available_mem_pct={}",
            self.jobs,
            self.links,
            value(self.cpu),
            value(self.available)
        );
        if let Some(c) = &self.costs {
            output.push_str(&format!(" cost_entries={}", c.entries.len()));
        }
        output
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn direct_costs_charge_only_extra_running_slots() {
        let mut budget = Budget::new(8, 2, true);
        budget.observe(Some((100, 50, 1024, 900)));
        budget.costs = Some(Costs {
            cores: 16,
            entries: Default::default(),
        });
        let mut raw = [0; 16];
        raw[..8].copy_from_slice(&512u64.to_be_bytes());
        raw[8..].copy_from_slice(&100u64.to_be_bytes());
        budget.record(1, raw);
        assert_eq!(budget.slots([1].into_iter()), 5);
        assert_eq!(budget.slots([2].into_iter()), 8);
        raw[..8].copy_from_slice(&1u64.to_be_bytes());
        raw[8..].copy_from_slice(&800u64.to_be_bytes());
        budget.record(1, raw);
        assert_eq!(budget.slots([1].into_iter()), 5);
        assert_eq!(budget.slots([1, 1, 1].into_iter()), 1);
        for i in 2..=257 {
            budget.record(i, raw);
        }
        assert_eq!(budget.slots([1].into_iter()), 8);
    }

    #[test]
    fn nested_cgroup_uses_tighter_memory_pressure() {
        use std::fs;
        let dir = std::env::temp_dir().join(format!("skyforge-cgroup-{}", std::process::id()));
        fs::create_dir(&dir).unwrap();
        fs::create_dir(dir.join("leaf")).unwrap();
        fs::write(dir.join("leaf/memory.max"), "max\n").unwrap();
        fs::write(dir.join("memory.max"), "1024\n").unwrap();
        fs::write(dir.join("memory.current"), "1024").unwrap();
        fs::write(dir.join("memory.stat"), "anon 960\ninactive_file 64\n").unwrap();
        assert_eq!(
            cgroup_memory(&dir, "0::/leaf\n", (8192, 4096)),
            Some((1024, 64))
        );
        assert_eq!(
            cgroup_memory(&dir, "0::/leaf", (8192, 10)),
            Some((8192, 10))
        );
        assert_eq!(cgroup_memory(&dir, "0::/../leaf", (8192, 10)), None);
        fs::remove_dir_all(dir).unwrap();
    }

    #[test]
    fn linux_counts_guest_once_and_uses_available_memory() {
        assert_eq!(
            parse(
                "cpu  10 2 6 70 5 4 1 2 7 1\ncpu0 1",
                "MemTotal: 100 kB\nMemFree: 1 kB\nMemAvailable: 32 kB"
            ),
            Some((100, 75, 100, 32))
        );
        assert_eq!(parse("cpu 1", ""), None);
    }

    #[test]
    fn cpu_requires_sustained_load_and_recovers_gradually() {
        let mut b = Budget::new(12, 2, true);
        b.observe(Some((100, 50, 100, 50)));
        b.observe(Some((200, 52, 100, 50)));
        assert_eq!(b.jobs, 12);
        for t in 3..=20 {
            b.observe(Some((t * 100, 52, 100, 50)));
        }
        assert_eq!(b.jobs, 6);
        b.observe(Some((2100, 100, 100, 50)));
        assert_eq!(b.jobs, 7);
        b.observe(None);
        assert_eq!((b.jobs, b.links), (12, 2));
    }

    #[test]
    fn memory_pressure_keeps_a_path_to_progress() {
        let mut b = Budget::new(12, 3, true);
        b.observe(Some((100, 70, 100, 8)));
        assert_eq!((b.jobs, b.links), (6, 1));
        b.observe(Some((200, 90, 100, 3)));
        assert_eq!((b.jobs, b.links), (1, 1));
        b.observe(Some((300, 160, 100, 12)));
        assert_eq!(b.jobs, 1);
        for t in 4..=20 {
            b.observe(Some((t * 100, t * 60, 100, 25)));
        }
        assert_eq!((b.jobs, b.links), (12, 3));
    }
}
