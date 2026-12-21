//! Per-command observation only. No shared log or lock in ordinary builds.
use std::{
    env, fs,
    io::{self, Write},
    path::PathBuf,
    process::{self, Command, ExitStatus},
    time::{Duration, Instant},
};

const OUTPUT: &str = "SKYFORGE_INTERNAL_REPORT";

pub struct Report(PathBuf);

impl Report {
    pub fn start(cmd: &mut Command) -> io::Result<Self> {
        let dir = env::temp_dir().join(format!("skyforge-report-{}", process::id()));
        let builder = fs::DirBuilder::new();
        #[cfg(unix)]
        {
            use std::os::unix::fs::DirBuilderExt;
            let mut builder = builder;
            builder.mode(0o700).create(&dir)?;
        }
        #[cfg(not(unix))]
        builder.create(&dir)?;
        cmd.env(OUTPUT, &dir);
        Ok(Self(dir))
    }

    pub fn run(&self, cmd: &mut Command) -> io::Result<ExitStatus> {
        let now = Instant::now();
        let result = cmd.status()?;
        let elapsed = now.elapsed();
        let mut totals = [0u128; 7];
        let mut workers = 0;
        for entry in fs::read_dir(&self.0)?.flatten() {
            if !entry.file_type().is_ok_and(|t| t.is_file())
                || !entry.metadata().is_ok_and(|m| m.len() < 512)
            {
                continue;
            }
            let Ok(row) = fs::read_to_string(entry.path()) else {
                continue;
            };
            let Ok(row) = row
                .split_whitespace()
                .map(str::parse::<u128>)
                .collect::<Result<Vec<_>, _>>()
            else {
                continue;
            };
            if row.len() != totals.len() {
                continue;
            }
            for (total, value) in totals.iter_mut().zip(row) {
                *total = total.saturating_add(value);
            }
            workers += 1;
        }
        let [wait, child, cpu, sampled, shared, prepared, fallback] = totals;
        let cpu = if sampled != 0 && sampled == workers {
            format!("{} ms", cpu / 1000)
        } else {
            "unknown".into()
        };
        eprintln!("skyforge: wall={} ms, completed compiler wrappers={workers}, prepared driver={prepared}, shared histories requested={shared}, unscheduled={fallback}", elapsed.as_millis());
        eprintln!(
            "skyforge: summed admission={} ms, summed child elapsed={} ms, direct child CPU={cpu}",
            wait / 1000,
            child / 1000
        );
        eprintln!("skyforge: rustc cache acceptance and object reuse unknown");
        Ok(result)
    }
}

impl Drop for Report {
    fn drop(&mut self) {
        let _ = fs::remove_dir_all(&self.0);
    }
}

pub fn destination() -> Option<PathBuf> {
    crate::variable(OUTPUT).map(PathBuf::from)
}

pub fn record(
    dir: PathBuf,
    wait: Duration,
    child: Duration,
    fields: &str,
    shared: bool,
    prepared: bool,
    fallback: bool,
) {
    let cpu = fields
        .split_whitespace()
        .find_map(|f| f.strip_prefix("cpu_us="))
        .and_then(|s| s.parse::<u64>().ok());
    if let Ok(mut f) = fs::File::create_new(dir.join(process::id().to_string())) {
        let _ = writeln!(
            f,
            "{} {} {} {} {} {} {}",
            wait.as_micros(),
            child.as_micros(),
            cpu.unwrap_or(0),
            cpu.is_some() as u8,
            shared as u8,
            prepared as u8,
            fallback as u8
        );
    }
}
