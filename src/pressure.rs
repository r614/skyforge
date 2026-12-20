//! Optional host-wide admission feedback. Never revoke a running lease.
use std::time::{Duration, Instant};

const PERIOD: Duration = Duration::from_millis(500);

#[cfg(windows)]
use crate::resources::system;

#[cfg(target_os = "linux")]
fn system() -> Option<(u64, u64, u64, u64)> {
    parse(
        &std::fs::read_to_string("/proc/stat").ok()?,
        &std::fs::read_to_string("/proc/meminfo").ok()?,
    )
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
    ceiling: (usize, usize),
    pub jobs: usize,
    pub links: usize,
    next: Option<Instant>,
    previous: Option<(u64, u64)>,
    busy: bool,
    cpu: Option<u64>,
    available: Option<u64>,
}

impl Budget {
    pub fn new(jobs: usize, links: usize, adaptive: bool) -> Self {
        Self {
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
        let Some((total, idle, free)) =
            sample.and_then(|(t, i, m, f)| Some((t, i, percent(f, m)?)))
        else {
            *self = Self::new(max, links, true);
            return;
        };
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
        format!(
            " adaptive=1 effective_jobs={} effective_link_jobs={} cpu_pct={} available_mem_pct={}",
            self.jobs,
            self.links,
            value(self.cpu),
            value(self.available)
        )
    }
}

#[cfg(test)]
mod tests {
    use super::*;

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
