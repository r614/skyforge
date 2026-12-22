//! Cargo calls this executor only after its normal dirty-unit decision.
use crate::compiler::{BuildContext, CompileMode, CrateType, DefaultExecutor, Executor, Unit};
use crate::workspace::{PackageId, Target};
use anyhow::{Context, Result, bail, ensure};
use cargo_util::ProcessBuilder;
use std::collections::{HashMap, HashSet};
use std::ffi::{OsStr, OsString};
use std::io::{self, BufRead, BufReader, Read, Write};
use std::path::PathBuf;
use std::process::{Child, Command, Stdio};
use std::sync::atomic::{AtomicUsize, Ordering::Relaxed};
use std::sync::{Mutex, OnceLock, mpsc};
use std::thread;

#[path = "capture.rs"]
mod capture;
#[path = "../../../driver/src/eligibility.rs"]
mod eligibility;

type Library = (PackageId, Target, CompileMode);

fn reserved(key: &OsStr) -> bool {
    const PREFIX: &[u8] = b"SKYFORGE_INTERNAL_REGISTRY_V1_";
    key.as_encoded_bytes()
        .get(..PREFIX.len())
        .is_some_and(|s| s == PREFIX || (cfg!(windows) && s.eq_ignore_ascii_case(PREFIX)))
}

pub(super) struct Pool {
    driver: PathBuf,
    sccache: Option<PathBuf>,
    pub(super) registry: super::registry::Cache,
    libraries: HashMap<Library, bool>,
    codegen: bool,
    driver_protocol: OnceLock<bool>,
    cache_protocol: OnceLock<bool>,
    cache_paths: AtomicUsize,
    slots: Vec<Slot>,
    compact: bool,
    spawned: AtomicUsize,
    reused: AtomicUsize,
    fallback: AtomicUsize,
    trace: bool,
}

struct Slot {
    unit: (PackageId, Target, CompileMode),
    captured: bool,
    idle: Mutex<Option<(Identity, Worker)>>,
}

// Carry only eligible idle compilers across a fresh Cargo resolution. The
// old registry cache, graph and compiler routing decisions stay behind.
pub(super) struct Parked {
    slots: Vec<Slot>,
    jobs: u32,
    server: jobserver::Client,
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
        if current.target.proc_macro()
            || current
                .target
                .rustc_crate_types()
                .contains(&CrateType::ProcMacro)
        {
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

// A separate metadata identity keeps opt-in development objects and
// every consumer in their own Cargo fingerprint and rustc history.
pub(crate) fn library_metadata(bcx: &BuildContext<'_, '_>, unit: &Unit) -> Option<&'static str> {
    use super::library_marker;
    let enabled = |name| bcx.gctx.get_env_os(name) == Some("1".as_ref());
    let marker = match (
        enabled("SKYFORGE_LITERAL_DATA"),
        bcx.gctx
            .get_env_os("SKYFORGE_OUTLINE")
            .and_then(|v| v.to_str()),
    ) {
        (false, Some("scalar")) => library_marker::SCALAR,
        (true, Some("scalar")) => library_marker::DATA_SCALAR,
        (false, Some("1")) => library_marker::OUTLINE,
        (true, Some("1")) => library_marker::BOTH,
        (true, _) => library_marker::DATA,
        (false, _) => return None,
    };
    (enabled("SKYFORGE_SESSION_DRIVER")
        && unit.mode == CompileMode::Build
        && unit.kind.is_host()
        && unit.profile.incremental
        && unit.profile.opt_level.as_str() != "0"
        && unit.profile.codegen_backend.is_none()
        && unit.profile.rustflags.is_empty()
        && bcx.ws.is_member(&unit.pkg)
        && unit.target.is_lib()
        && matches!(
            unit.target.rustc_crate_types().as_slice(),
            [CrateType::Lib | CrateType::Rlib]
        )
        && unit.rustflags.is_empty()
        && bcx.extra_args_for(unit).is_none()
        && !uses_macro(bcx, unit))
    .then_some(marker)
}

// Cargo can retry with an argument file. sccache 0.18 expands that file
// again when launching its dep-info probe, which can fail with Win32 206.
// Keep long commands on Cargo's own response-file path.
fn fits_cache_probe(cmd: &ProcessBuilder) -> bool {
    if !cfg!(windows) {
        return true;
    }
    let bytes: usize = std::iter::once(cmd.get_program())
        .chain(cmd.get_args())
        .map(|arg| {
            let s = arg.as_encoded_bytes();
            s.len() + 3 + s.iter().filter(|&&b| matches!(b, b'"' | b'\\')).count()
        })
        .sum();
    bytes + std::env::temp_dir().as_os_str().len() + 128 < 32_767
}

// Executor::exec doesn't receive the feature set, profile or host/target
// variant. A single unsafe variant disqualifies the whole tuple.
fn libraries(bcx: &BuildContext<'_, '_>) -> HashMap<Library, bool> {
    let mut allowed = HashMap::new();
    let mut denied = HashSet::new();
    for u in bcx.unit_graph.keys() {
        let id = u.pkg.package_id();
        if !id.source_id().is_crates_io() || u.mode != CompileMode::Build || !u.target.is_lib() {
            continue;
        }
        let key = (id, u.target.clone(), u.mode);
        if u.rustflags.is_empty()
            && bcx.extra_args_for(u).is_none()
            && matches!(
                u.target.rustc_crate_types().as_slice(),
                [CrateType::Lib | CrateType::Rlib]
            )
        {
            *allowed.entry(key).or_insert(false) |= uses_macro(bcx, u);
        } else {
            denied.insert(key);
        }
    }
    allowed.retain(|key, _| !denied.contains(key));
    allowed
}

impl Pool {
    pub(super) fn new(
        bcx: &BuildContext<'_, '_>,
        trace: bool,
        reusable: bool,
        retain_graph: bool,
    ) -> Result<Self> {
        ensure!(
            !std::env::vars_os().any(|(key, _)| reserved(&key)),
            "reserved Skyforge registry environment variable"
        );
        let configured = bcx
            .gctx
            .get_env("SKYFORGE_RUSTC_WORKERS")
            .ok()
            .map(|n| n.parse::<usize>())
            .transpose()?;
        let managed = cfg!(all(target_os = "linux", target_env = "gnu"))
            && bcx.gctx.get_env_os("SKYFORGE_SESSION_DRIVER") == Some("1".as_ref());
        // Two simultaneous copies on a two-CPU allocation peaked above
        // Cargo with just the worker limit or just the thread limits.
        // Keep the normal policy for larger allocations and explicit
        // worker choices. Cargo still controls unit-level parallelism.
        let automatic = managed && configured.is_none();
        // Match the launcher's one-worker reservation on a small CPU
        // allocation even for a project that requests more parallel jobs.
        // In that case leave the compiler and linker job counts alone.
        let small = automatic && std::thread::available_parallelism().is_ok_and(|n| n.get() <= 2);
        let compact = automatic && (bcx.jobs() == 1 || bcx.jobs() == 2 && small);
        let limit = configured.unwrap_or(if compact || small {
            1
        } else if managed {
            2
        } else {
            0
        });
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
                    u.pkg.package_id(),
                    &u.target,
                    u.mode,
                )
            });
            // A dev-dependency may be present on every test command,
            // even when this particular test never loads it. Only the
            // final executable can defer diagnostics until completion.
            let capture = bcx.gctx.get_env_os("SKYFORGE_CAPTURE_TESTS") == Some("1".as_ref())
                && bcx.gctx.get_env_os("SKYFORGE_SESSION_DRIVER") == Some("1".as_ref())
                && std::env::var_os("SKYFORGE_INTERNAL_READY").is_some();
            // Every variant of the same executor key must agree to
            // the protocol. A feature change can introduce a macro.
            for variants in candidates.chunk_by(|a, b| {
                a.pkg.package_id() == b.pkg.package_id() && a.target == b.target && a.mode == b.mode
            }) {
                let u = variants[0];
                let unit = (u.pkg.package_id(), u.target.clone(), u.mode);
                let captured = variants.iter().any(|v| uses_macro(bcx, v));
                if captured
                    && !(capture
                        && u.mode.is_rustc_test()
                        && variants.iter().all(|&v| {
                            capture::supported_flags(&v.rustflags)
                                && v.profile.rustflags.is_empty()
                                && bcx.extra_args_for(v).is_none()
                                && v.profile.codegen_backend.is_none()
                        }))
                {
                    continue;
                }
                slots.push(Slot {
                    unit,
                    captured,
                    idle: Mutex::new(None),
                });
                if slots.len() == limit {
                    break;
                }
            }
        }
        // For an ordinary command Cargo has just resolved this graph.
        // A dirty library can use the same checked entry even though
        // the next request must resolve again. Keep the separate sccache
        // and registry CGU protocols on their previous eligibility rules.
        let codegen = bcx.gctx.get_env_os("SKYFORGE_REGISTRY_CGU") == Some("1".as_ref())
            && bcx.rustc().wrapper.is_none();
        let libraries = if reusable
            && (retain_graph || (bcx.rustc().wrapper.is_none() && !codegen))
            && bcx.gctx.get_env_os("SKYFORGE_SESSION_DRIVER") == Some("1".as_ref())
            && bcx.gctx.get_env_os("SKYFORGE_REGISTRY_REUSE") != Some("0".as_ref())
        {
            libraries(bcx)
        } else {
            HashMap::new()
        };
        Ok(Self {
            driver,
            registry: super::registry::Cache::new(bcx),
            libraries,
            codegen,
            driver_protocol: OnceLock::new(),
            cache_protocol: OnceLock::new(),
            cache_paths: AtomicUsize::new(0),
            sccache: bcx
                .rustc()
                .wrapper
                .clone()
                .filter(|_| bcx.rustc().skyforge_sccache),
            slots,
            compact,
            trace,
            spawned: AtomicUsize::new(0),
            reused: AtomicUsize::new(0),
            fallback: AtomicUsize::new(0),
        })
    }

    pub(super) fn park(&self, jobs: u32, server: jobserver::Client) -> Parked {
        let slots = self
            .slots
            .iter()
            .filter_map(|slot| {
                let idle = slot.idle.lock().ok()?.take()?;
                Some(Slot {
                    unit: slot.unit.clone(),
                    captured: slot.captured,
                    idle: Mutex::new(Some(idle)),
                })
            })
            .collect();
        Parked {
            slots,
            jobs,
            server,
        }
    }

    pub(super) fn resume(&mut self, parked: Parked, jobs: u32) -> Option<jobserver::Client> {
        if jobs != parked.jobs || self.slots.is_empty() {
            return None;
        }
        for slot in parked.slots {
            if let Some(fresh) = self
                .slots
                .iter_mut()
                .find(|s| s.unit == slot.unit && s.captured == slot.captured)
            {
                // exec still checks the entire effective compiler command
                // and the worker's liveness before sending a request.
                *fresh = slot;
            }
        }
        Some(parked.server)
    }

    pub(super) fn cache_paths(&self) -> usize {
        self.cache_paths.swap(0, Relaxed)
    }

    fn supports_protocol(&self) -> bool {
        *self.driver_protocol.get_or_init(|| {
            let protocol = if self.codegen {
                "skyforge-cgu-v1"
            } else {
                "skyforge-registry-v1"
            };
            Command::new(&self.driver)
                .arg(format!("--{protocol}"))
                .output()
                .is_ok_and(|out| {
                    out.status.success() && out.stdout.trim_ascii() == protocol.as_bytes()
                })
        })
    }

    // sccache 0.18 keys every CARGO_* variable (with a few exceptions)
    // even when rustc never reads it. Transport the checkout-specific value
    // through the *matching* driver. It restores it for both dep-info and
    // compilation. env! and option_env! then enter the key via # env-dep.
    fn cache_directory(&self, cache: &std::path::Path, cmd: &mut ProcessBuilder, request: &str) {
        const DIR: &str = "CARGO_RUSTC_CURRENT_DIR";
        const KEY: &str = "CARGO_SKYFORGE_ENV_V1";
        let Some(value) = cmd.get_env(DIR) else {
            return;
        };
        if !std::path::Path::new(&value).is_absolute()
            || value.to_str().is_none_or(|s| s.contains(['\n', '\r']))
            || cmd.get_env(KEY).is_some()
            || (cfg!(windows)
                && cmd.get_envs().keys().any(|k| {
                    [DIR, KEY]
                        .iter()
                        .any(|name| k != name && k.eq_ignore_ascii_case(name))
                }))
        {
            return;
        }
        if *self.cache_protocol.get_or_init(|| {
            Command::new(cache)
                .arg("--version")
                .output()
                .is_ok_and(|out| {
                    out.status.success() && out.stdout.trim_ascii() == b"sccache 0.18.0"
                })
        }) {
            cmd.env_remove(DIR).env(KEY, "1").env(request, value);
            self.cache_paths.fetch_add(1, Relaxed);
        }
    }

    fn request(cmd: &ProcessBuilder) -> Option<String> {
        let build = std::env::var("SKYFORGE_BUILD").ok()?.parse::<u32>().ok()?;
        let key = format!("SKYFORGE_INTERNAL_REGISTRY_V1_{build}");
        if cmd.get_env("SKYFORGE_SESSION_DRIVER").as_deref() != Some(OsStr::new("1"))
            || cmd.get_env("SKYFORGE_BUILD") != std::env::var_os("SKYFORGE_BUILD")
            || cmd.get_env(&key).is_some()
            || (cfg!(windows)
                && cmd.get_envs().keys().any(|k| {
                    ["SKYFORGE_SESSION_DRIVER", "SKYFORGE_BUILD", &key]
                        .iter()
                        .any(|name| k != name && k.eq_ignore_ascii_case(name))
                }))
        {
            return None;
        }
        Some(key)
    }

    pub(super) fn has_workers(&self) -> bool {
        // Called only between builds. A reserved slot can be empty after
        // an unsupported invocation, a fresh build or worker retirement.
        self.slots
            .iter()
            .any(|slot| slot.idle.lock().is_ok_and(|idle| idle.is_some()))
    }

    pub(super) fn release_workers(&self) {
        for slot in &self.slots {
            // A running worker is always taken out of its slot. Drop the
            // mutex before closing the idle process and waiting for exit.
            let idle = slot.idle.lock().ok().and_then(|mut slot| slot.take());
            drop(idle);
        }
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
        {
            return None;
        }
        let allowed = if slot.captured {
            eligibility::captured_test
        } else {
            eligibility::eligible
        };
        if !allowed(
            &cmd.get_args()
                .map(|s| s.to_str())
                .collect::<Option<Vec<_>>>()?,
        ) {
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
        // Check the effective command before *any* worker or fallback.
        // A build script or forced [env] entry can override the build id too.
        ensure!(
            !cmd.get_envs()
                .iter()
                .any(|(key, value)| value.is_some() && reserved(OsStr::new(key))),
            "reserved Skyforge registry environment variable"
        );
        // Limit backend overlap for local jobs on small allocations.
        // Respect explicit limits and external wrappers.
        let mut capped;
        let cmd = if self.compact
            && cmd.get_program() == self.driver.as_os_str()
            && !target.is_custom_build()
            && !target.proc_macro()
            && cmd.get_env("CARGO_PRIMARY_PACKAGE").as_deref() == Some(OsStr::new("1"))
        {
            capped = cmd.clone();
            for key in ["SKYFORGE_BACKEND_JOBS", "SKYFORGE_LLD_JOBS"] {
                if cmd.get_env(key).is_none() {
                    capped.env(key, "1");
                }
            }
            &capped
        } else {
            cmd
        };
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
                let spawn = if slot.captured {
                    capture::spawn
                } else {
                    Worker::spawn
                };
                match spawn(cmd) {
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
        let mut request = None;
        if cmd.get_program() == self.driver.as_os_str()
            && cmd.get_arg0().is_none()
            && cmd.get_env("CARGO_PRIMARY_PACKAGE").is_none()
            && let Some(&macros) = self.libraries.get(&(id, target.clone(), mode))
            && (!macros || self.codegen)
            && self.supports_protocol()
            && let Some(key) = Self::request(cmd)
        {
            if macros {
                return self
                    .registry
                    .incremental(cmd, id, target, mode, stdout, stderr, &key, self.trace);
            }
            request = Some(key);
        }
        if let Some(key) = &request
            && self.sccache.is_none()
        {
            return self
                .registry
                .exec(cmd, id, target, mode, stdout, stderr, key);
        }
        if let Some(cache) = &self.sccache
            && !cmd.get_args().any(|arg| {
                let arg = arg.as_encoded_bytes();
                arg.starts_with(b"incremental=") || arg.starts_with(b"-Cincremental=")
            })
            && fits_cache_probe(cmd)
        {
            let mut wrapped = cmd.clone().wrapped(Some(cache));
            if let Some(key) = &request {
                self.cache_directory(cache, &mut wrapped, key);
            }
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

enum Channel {
    Pipes(mpsc::Receiver<Event>),
    Capture(capture::Capture),
}

struct Worker {
    child: Child,
    channel: Channel,
    busy: bool,
}

impl Drop for Worker {
    fn drop(&mut self) {
        drop(self.child.stdin.take());
        if self.busy {
            // A partial frame must not leave a producer blocked on a full pipe.
            let _ = self.child.kill();
        } else if let Channel::Capture(channel) = &self.channel {
            channel.stop();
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
            channel: Channel::Pipes(events),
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
        let events = match &mut self.channel {
            Channel::Pipes(events) => events,
            Channel::Capture(channel) => {
                let status = channel.run(&mut self.child, stdout, stderr)?;
                self.busy = false;
                return Ok(status);
            }
        };
        self.child.stdin.as_mut().unwrap().write_all(b"R")?;
        let mut status = [None; 2];
        let mut result = Ok(());
        while status.contains(&None) {
            match events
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
