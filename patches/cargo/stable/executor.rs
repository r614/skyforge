//! Reuse a bounded number of same-command rustc processes, never a compiler result.
//! Cargo calls this executor only after its normal dirty-unit decision.
use crate::compiler::{BuildContext, CompileMode, DefaultExecutor, Executor, Unit};
use crate::workspace::{PackageId, Target};
use anyhow::{Context, Result, bail, ensure};
use cargo_util::ProcessBuilder;
use std::ffi::{OsStr, OsString};
use std::io::{self, BufRead, BufReader, Read, Write};
use std::path::PathBuf;
use std::process::{Child, Stdio};
use std::sync::atomic::{AtomicUsize, Ordering::Relaxed};
use std::sync::{Mutex, mpsc};
use std::thread;

#[path = "../../../driver/src/eligibility.rs"]
mod eligibility;

pub(super) struct Pool {
    driver: PathBuf,
    sccache: Option<PathBuf>,
    slots: Vec<Slot>,
    spawned: AtomicUsize,
    reused: AtomicUsize,
    fallback: AtomicUsize,
    trace: bool,
}

struct Slot {
    unit: (PackageId, Target, CompileMode),
    idle: Mutex<Option<(Identity, Worker)>>,
}

#[derive(Eq, PartialEq)]
struct Identity {
    args: Vec<OsString>,
    cwd: Option<PathBuf>,
    env: Vec<(OsString, Option<OsString>)>,
}

// Cargo may point at the same .rlib after a dependency is rebuilt. The
// invocation can stay the same: rustc reopens the dependency on every request.
// A macro can retain arbitrary state, so its *consumers* need fresh processes.
fn uses_macro(bcx: &BuildContext<'_, '_>, unit: &Unit) -> bool {
    let mut seen = std::collections::HashSet::new();
    let mut pending = vec![unit];
    while let Some(current) = pending.pop() {
        if current.target.proc_macro() {
            return true;
        }
        if !current.target.is_custom_build() && seen.insert(current) {
            if let Some(deps) = bcx.unit_graph.get(current) {
                pending.extend(deps.iter().map(|edge| &edge.unit));
            }
        }
    }
    false
}

impl Pool {
    pub(super) fn new(bcx: &BuildContext<'_, '_>, trace: bool, reusable: bool) -> Result<Self> {
        let limit = bcx
            .gctx
            .get_env("SKYFORGE_RUSTC_WORKERS")
            .ok()
            .map(|n| n.parse::<usize>())
            .transpose()?
            .unwrap_or(0);
        ensure!(limit <= 8, "SKYFORGE_RUSTC_WORKERS must be in 0..=8");
        let driver = std::env::current_exe()?
            .with_file_name(format!("skyforge-rustc{}", std::env::consts::EXE_SUFFIX));
        // Give the same local units slots across iterations. An LRU smaller
        // than a suite of integration tests can miss on every single edit.
        let mut slots = Vec::new();
        if limit > 0 && reusable {
            let primary: std::collections::HashSet<_> =
                bcx.roots.iter().map(|u| u.pkg.package_id()).collect();
            let mut candidates = bcx
                .unit_graph
                .keys()
                .filter(|u| {
                    let id = u.pkg.package_id();
                    id.source_id().is_path()
                        && primary.contains(&id)
                        && !u.target.is_custom_build()
                        && !u.target.proc_macro()
                        && (u.mode.is_rustc_test() || (limit > 1 && u.mode == CompileMode::Build))
                })
                .collect::<Vec<_>>();
            // Prefer a library consumed by multiple tests, then test binaries.
            candidates.sort_unstable_by_key(|&u| {
                (
                    !(u.target.is_lib() && u.mode == CompileMode::Build),
                    !u.mode.is_rustc_test(),
                    u,
                )
            });
            for u in candidates {
                let unit = (u.pkg.package_id(), u.target.clone(), u.mode);
                if !slots.iter().any(|s: &Slot| s.unit == unit) && !uses_macro(bcx, u) {
                    slots.push(Slot {
                        unit,
                        idle: Mutex::new(None),
                    });
                    if slots.len() == limit {
                        break;
                    }
                }
            }
        }
        Ok(Self {
            driver,
            sccache: bcx
                .rustc()
                .wrapper
                .clone()
                .filter(|_| bcx.rustc().skyforge_sccache),
            slots,
            trace,
            spawned: AtomicUsize::new(0),
            reused: AtomicUsize::new(0),
            fallback: AtomicUsize::new(0),
        })
    }

    pub(super) fn counts(&self) -> (usize, usize, usize) {
        (
            self.spawned.swap(0, Relaxed),
            self.reused.swap(0, Relaxed),
            self.fallback.swap(0, Relaxed),
        )
    }

    fn identity(
        &self,
        cmd: &ProcessBuilder,
        id: PackageId,
        target: &Target,
        mode: CompileMode,
    ) -> Option<(&Slot, Identity)> {
        let slot = self.slots.iter().find(|slot| {
            let (pkg, t, m) = &slot.unit;
            *pkg == id && t == target && *m == mode
        })?;
        if cmd.get_arg0().is_some()
            || cmd.get_program() != self.driver.as_os_str()
            || cmd.get_env("CARGO_PRIMARY_PACKAGE").as_deref() != Some(OsStr::new("1"))
            || !eligibility::eligible(
                &cmd.get_args()
                    .map(|s| s.to_str())
                    .collect::<Option<Vec<_>>>()?,
            )
        {
            return None;
        }
        let command = cmd.build_command();
        Some((
            slot,
            Identity {
                args: command.get_args().map(OsStr::to_owned).collect(),
                cwd: command.get_current_dir().map(ToOwned::to_owned),
                env: command
                    .get_envs()
                    .map(|(k, v)| (k.to_owned(), v.map(OsStr::to_owned)))
                    .collect(),
            },
        ))
    }
}

impl Executor for Pool {
    fn exec(
        &self,
        cmd: &ProcessBuilder,
        id: PackageId,
        target: &Target,
        mode: CompileMode,
        stdout: &mut dyn FnMut(&str) -> Result<()>,
        stderr: &mut dyn FnMut(&str) -> Result<()>,
    ) -> Result<()> {
        // A busy slot never blocks a concurrent compilation. It can only
        // belong to the same package, target and mode.
        if let Some((slot, identity)) = self.identity(cmd, id, target, mode)
            && let Ok(mut idle) = slot.idle.try_lock()
        {
            // Only replace a dead worker before submitting a request. Any
            // failure after submission is a build failure, never a replay.
            let cached = idle.take().and_then(|(key, mut worker)| {
                let reason = if key != identity {
                    "command changed"
                } else if matches!(worker.child.try_wait(), Ok(None)) {
                    return Some(worker);
                } else {
                    "process unavailable"
                };
                if self.trace {
                    eprintln!(
                        "skyforge: replacing worker for {} ({reason})",
                        target.name()
                    );
                }
                None
            });
            let worker = if let Some(worker) = cached {
                self.reused.fetch_add(1, Relaxed);
                Some(worker)
            } else {
                match Worker::spawn(cmd) {
                    Ok(worker) => {
                        self.spawned.fetch_add(1, Relaxed);
                        Some(worker)
                    }
                    Err(e) => {
                        // No request sent. Preserve Cargo's argument-file fallback.
                        if self.trace {
                            eprintln!("skyforge: compiler worker unavailable ({e})");
                        }
                        None
                    }
                }
            };
            if let Some(mut worker) = worker {
                match worker.run(stdout, stderr)? {
                    0 => {
                        *idle = Some((identity, worker));
                        return Ok(());
                    }
                    1 => bail!("rustc worker reported a compilation error"),
                    2 => {} // Unsupported, no compiler work performed.
                    3 => {
                        if self.trace {
                            eprintln!("skyforge: worker retired for {}", target.name());
                        }
                        return Ok(());
                    }
                    _ => bail!("invalid rustc worker response"),
                }
            }
        }
        self.fallback.fetch_add(1, Relaxed);
        if let Some(cache) = &self.sccache
            && !cmd.get_args().any(|arg| {
                let arg = arg.as_encoded_bytes();
                arg.starts_with(b"incremental=") || arg.starts_with(b"-Cincremental=")
            })
        {
            let mut wrapped = cmd.clone().wrapped(Some(cache));
            // Cargo has already selected the profile. sccache 0.18 rejects
            // these switches before reading the actual compiler arguments.
            for key in ["CARGO_INCREMENTAL", "CARGO_BUILD_INCREMENTAL"] {
                if wrapped.get_env(key).as_deref() == Some(OsStr::new("1")) {
                    wrapped.env_remove(key);
                }
            }
            return DefaultExecutor.exec(&wrapped, id, target, mode, stdout, stderr);
        }
        DefaultExecutor.exec(cmd, id, target, mode, stdout, stderr)
    }
}

enum Event {
    Line(usize, Vec<u8>),
    Done(usize, u8),
    Closed(usize),
}

struct Worker {
    child: Child,
    events: mpsc::Receiver<Event>,
    busy: bool,
}

impl Drop for Worker {
    fn drop(&mut self) {
        drop(self.child.stdin.take());
        if self.busy {
            // A partial frame must not leave a producer blocked on a full pipe.
            let _ = self.child.kill();
        }
        let _ = self.child.wait();
    }
}

impl Worker {
    fn spawn(cmd: &ProcessBuilder) -> io::Result<Self> {
        let mut worker = cmd.clone();
        let args = std::iter::once(OsStr::new("--skyforge-worker-v1"))
            .chain(cmd.get_args().map(OsString::as_os_str))
            .collect::<Vec<_>>();
        worker.args_replace(&args);
        let mut child = worker
            .build_command()
            .stdin(Stdio::piped())
            .stdout(Stdio::piped())
            .stderr(Stdio::piped())
            .spawn()?;
        let (tx, events) = mpsc::sync_channel(64);
        let out = child.stdout.take().unwrap();
        let err = child.stderr.take().unwrap();
        let worker = Self {
            child,
            events,
            busy: false,
        };
        for (which, stream) in [Box::new(out) as Box<dyn Read + Send>, Box::new(err)]
            .into_iter()
            .enumerate()
        {
            let tx = tx.clone();
            thread::Builder::new()
                .name("skyforge-stream".into())
                .spawn(move || {
                    let _ = pump(which, stream, &tx);
                    let _ = tx.send(Event::Closed(which));
                })?;
        }
        Ok(worker)
    }

    fn run(
        &mut self,
        stdout: &mut dyn FnMut(&str) -> Result<()>,
        stderr: &mut dyn FnMut(&str) -> Result<()>,
    ) -> Result<u8> {
        self.busy = true;
        self.child.stdin.as_mut().unwrap().write_all(b"R")?;
        let mut status = [None; 2];
        let mut result = Ok(());
        while status.contains(&None) {
            match self
                .events
                .recv()
                .context("rustc worker exited before returning a result")?
            {
                Event::Line(which, line) => {
                    ensure!(
                        status[which].is_none(),
                        "unexpected output from idle compiler"
                    );
                    if result.is_ok() {
                        let line = String::from_utf8_lossy(&line);
                        result = if which == 0 {
                            stdout(&line)
                        } else {
                            stderr(&line)
                        };
                    }
                }
                Event::Done(which, code) => {
                    ensure!(
                        status[which].replace(code).is_none(),
                        "duplicate compiler result"
                    );
                }
                Event::Closed(which) => ensure!(
                    status[which].is_some(),
                    "rustc worker pipe closed before result"
                ),
            }
        }
        result?;
        ensure!(status[0] == status[1], "inconsistent rustc worker results");
        self.busy = false;
        Ok(status[0].unwrap())
    }
}

// Stream complete diagnostic lines while rustc runs. In particular Cargo
// needs metadata-available notifications before code generation finishes.
fn pump(which: usize, input: impl Read, tx: &mpsc::SyncSender<Event>) -> Result<()> {
    let mut reader = BufReader::new(input);
    let mut line = Vec::new();
    loop {
        let bytes = reader.fill_buf()?;
        if bytes.is_empty() {
            return Ok(());
        }
        let Some(end) = bytes.iter().position(|b| *b == b'\n' || *b == 0) else {
            let n = bytes.len();
            line.extend_from_slice(bytes);
            reader.consume(n);
            continue;
        };
        let marker = bytes[end] == 0;
        line.extend_from_slice(&bytes[..end]);
        reader.consume(end + 1);
        if !marker || !line.is_empty() {
            if line.last() == Some(&b'\r') {
                line.pop();
            }
            tx.send(Event::Line(which, std::mem::take(&mut line)))?;
        }
        if marker {
            let mut status = [0];
            reader.read_exact(&mut status)?;
            tx.send(Event::Done(which, status[0]))?;
        }
    }
}
