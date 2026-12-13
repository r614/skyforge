//! Opt-in concurrent release-test benchmark. Each mode gets fresh Git and Cargo state.
#[path = "fixture.rs"]
mod fixture;

use fixture::{checked, Fixture};
use std::{env, ffi::OsString, fs, io, path::Path, thread, time::Instant};

const HELP: &str = "cargo skyforge benchmark [--agents 3] [--edits 3] [--workload same|divergent] [--mode scheduled,share]
  --agents  comma-separated counts in 1..=32
  --edits   number of warm edits after the first wave (0..=1000)
  --mode    comma-separated subset of vanilla,sccache,incremental,scheduled,cold,share
            cold starts sharing from scratch, share times a separate baseline
  --workload same edits one function across all agents (default), divergent edits separate modules";

const MODULES: usize = 48;

pub fn run(args: &[OsString]) -> io::Result<()> {
    let invalid = || io::Error::new(io::ErrorKind::InvalidInput, HELP);
    let (mut agents, mut modes, mut workload, mut edits) = ("3", "scheduled,share", "same", 3usize);
    let mut args = args.iter();
    while let Some(key) = args.next() {
        if key == "--help" || key == "-h" {
            println!("{HELP}");
            return Ok(());
        }
        let val = args.next().and_then(|s| s.to_str()).ok_or_else(invalid)?;
        match key.to_str() {
            Some("--agents") => agents = val,
            Some("--edits") => {
                edits = val
                    .parse()
                    .ok()
                    .filter(|n| *n <= 1000)
                    .ok_or_else(invalid)?
            }
            Some("--mode") => modes = val,
            Some("--workload") if matches!(val, "same" | "divergent") => workload = val,
            _ => return Err(invalid()),
        }
    }
    let counts = agents
        .split(',')
        .map(|s| {
            s.parse::<usize>()
                .ok()
                .filter(|n| (1..=32).contains(n))
                .ok_or_else(invalid)
        })
        .collect::<io::Result<Vec<_>>>()?;
    if modes.split(',').any(|s| {
        !matches!(
            s,
            "vanilla" | "sccache" | "incremental" | "scheduled" | "cold" | "share"
        )
    }) {
        return Err(invalid());
    }
    for count in counts {
        for mode in modes.split(',') {
            let f = Fixture::create(env::current_exe()?, MODULES, count)?;
            let label = format!("mode={mode} agents={count} workload={workload}");
            if workload == "divergent" {
                prepare_divergent(&f.trees[0], count)?;
            }
            if matches!(mode, "scheduled" | "share") {
                wave(&f, mode, &label, None)?;
            }
            f.checkout()?;
            if workload == "divergent" {
                for tree in &f.trees[1..] {
                    fs::copy(f.trees[0].join("src/input.rs"), tree.join("src/input.rs"))?;
                    for i in 1..=count {
                        let path = format!("src/m{i}.rs");
                        fs::copy(f.trees[0].join(&path), tree.join(path))?;
                    }
                }
            }
            for edit in 0..=edits {
                for (agent, tree) in f.trees.iter().enumerate().skip(1) {
                    let value = edit * 100 + agent;
                    if workload == "same" {
                        Fixture::edit(tree, value)?;
                    } else {
                        let path = format!("src/m{agent}.rs");
                        let source = fs::read_to_string(f.trees[0].join(&path))?;
                        fs::write(
                            tree.join(path),
                            source
                                .replace("marker()->u64{0}", &format!("marker()->u64{{{value}}}")),
                        )?;
                        fs::write(tree.join("expected"), value.to_string())?;
                    }
                }
                wave(&f, mode, &label, Some(edit))?;
            }
            if matches!(mode, "cold" | "share") {
                let stats = checked(f.command(0, true)?.arg("stats").output()?)?;
                println!(
                    "{label} {}",
                    stats
                        .lines()
                        .find(|line| line.contains("logical_bytes="))
                        .unwrap_or(stats.trim())
                );
            }
        }
    }
    Ok(())
}

// The oracle checks both the identity of the edited module and the absence
// of other agents' edits. The disk expectation is read by the test at runtime.
fn prepare_divergent(base: &Path, agents: usize) -> io::Result<()> {
    let mut input = String::from("pub fn value()->u64{let mut result=0; for (i,v) in [");
    for i in 1..=agents {
        let path = base.join(format!("src/m{i}.rs"));
        let mut source = fs::read_to_string(&path)?;
        source.push_str("\n#[inline(never)] pub fn marker()->u64{0}\n");
        fs::write(path, source)?;
        input.push_str(&format!("crate::m{i}::marker(),"));
    }
    input.push_str("].into_iter().enumerate(){if v!=0{assert_eq!(result,0);assert_eq!(i as u64+1,v%100);result=v;}}result}");
    fs::write(base.join("src/input.rs"), input)
}

fn wave(f: &Fixture, mode: &str, label: &str, edit: Option<usize>) -> io::Result<()> {
    let skyforge = matches!(mode, "scheduled" | "cold" | "share");
    let agents = if edit.is_some() {
        1..f.trees.len()
    } else {
        0..1
    };
    let start = Instant::now();
    // Drain each child concurrently. Sequential wait_with_output would bias
    // latency percentiles and block verbose compilers on full output pipes.
    let samples = thread::scope(|scope| {
        let workers = agents
            .map(|i| {
                scope.spawn(move || {
                    let mut cmd = f.command(i, skyforge)?;
                    if matches!(mode, "cold" | "share") {
                        cmd.arg("share");
                    } else {
                        // Override any global Cargo config pointing at a common target.
                        let target = f.trees[i].join("target");
                        cmd.env("CARGO_TARGET_DIR", &target)
                            .env("CARGO_BUILD_BUILD_DIR", &target);
                    }
                    if skyforge {
                        cmd.env("RUSTC_WRAPPER", "");
                    } else {
                        cmd.env(
                            "RUSTC_WRAPPER",
                            if mode == "sccache" { "sccache" } else { "" },
                        );
                    }
                    cmd.env("RUSTC_WORKSPACE_WRAPPER", "")
                        .env("CARGO_BUILD_JOBS", "8")
                        .env(
                            "CARGO_INCREMENTAL",
                            if matches!(mode, "vanilla" | "sccache") {
                                "0"
                            } else {
                                "1"
                            },
                        )
                        .args(["test", "--release", "--offline", "--lib"]);
                    let begin = Instant::now();
                    let output = cmd.output()?;
                    let elapsed = begin.elapsed().as_micros();
                    let msg = checked(output)?;
                    if !msg.contains(&format!("test result: ok. {} passed", MODULES + 1)) {
                        return Err(io::Error::other(format!(
                            "agent={i} missing runtime checks: {msg}"
                        )));
                    }
                    Ok((elapsed, msg))
                })
            })
            .collect::<Vec<_>>();
        workers
            .into_iter()
            .map(|worker| worker.join().unwrap())
            .collect::<io::Result<Vec<_>>>()
    })?;
    let wall = start.elapsed().as_micros();
    let mut latencies: Vec<_> = samples.iter().map(|s| s.0).collect();
    latencies.sort_unstable();
    let p = |q: usize| latencies[(latencies.len() * q).div_ceil(100) - 1];
    let phase = edit.map_or_else(|| "seed".into(), |i| i.to_string());
    let metrics = if skyforge {
        summarize(samples.iter().flat_map(|s| s.1.lines()))
    } else {
        String::new()
    };
    println!(
        "{label} edit={phase} wall_us={wall} p50_us={} p95_us={} p99_us={}{metrics}",
        p(50),
        p(95),
        p(99)
    );
    Ok(())
}

fn summarize<'a>(lines: impl Iterator<Item = &'a str>) -> String {
    let mut candidates = 0;
    let mut records = vec![];
    for line in lines {
        if line.contains("skyforge: candidate ") {
            candidates += 1;
        }
        if let Some((_, fields)) = line.split_once("skyforge: metrics ") {
            records.push(fields);
        }
    }
    let mut summary = format!(" invocations={} candidates={candidates}", records.len());
    if records.is_empty() {
        return summary;
    }
    for key in [
        "admission_us",
        "child_us",
        "cpu_us",
        "peak_ws_bytes",
        "io_read_bytes",
        "io_write_bytes",
    ] {
        let values = records
            .iter()
            .map(|record| {
                record.split_whitespace().find_map(|field| {
                    let (k, v) = field.split_once('=')?;
                    if k == key {
                        v.parse::<u128>().ok()
                    } else {
                        None
                    }
                })
            })
            .collect::<Option<Vec<_>>>();
        // A partial total would understate the wave's resource use.
        if let Some(values) = values {
            let total = if key == "peak_ws_bytes" {
                values.into_iter().max().unwrap()
            } else {
                values.into_iter().sum()
            };
            summary.push_str(&format!(" {key}={total}"));
        }
    }
    summary
}

#[test]
fn sums_only_complete_metrics() {
    assert_eq!(
        summarize(
            [
                "skyforge: candidate x",
                "skyforge: metrics admission_us=20 peak_ws_bytes=5 cpu_us=2",
                "skyforge: metrics admission_us=1 peak_ws_bytes=3"
            ]
            .into_iter()
        ),
        " invocations=2 candidates=1 admission_us=21 peak_ws_bytes=5"
    );
}
