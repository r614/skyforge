//! Foreground test sessions for one immutable command and environment.
//! Keep Cargo's graph. Every request gets a new BuildRunner, lock acquisition,
//! fingerprint walk, build script evaluation, and test process.
use crate::compiler::{BuildRunner, Compilation, Executor, UnitInterner};
use crate::context::WarningHandling;
use crate::ops::{self, CompileOptions};
use crate::util::cache_lock::CacheLockMode;
use crate::util::errors::CliResult;
use crate::workspace::Workspace;
use anyhow::{Context, Result, ensure};
use std::cell::{Cell, RefCell};
use std::io::{self, BufRead, IsTerminal, Write};
use std::sync::{Arc, mpsc};
use std::time::{Duration, Instant};

mod executor;
pub(crate) use executor::library_metadata;
pub(crate) mod foreground;
#[path = "../../../driver/src/library_marker.rs"]
mod library_marker;
mod registry;
pub mod validation;

thread_local! {
    static START: RefCell<Option<Result<validation::Start>>> = const { RefCell::new(None) };
    static AGAIN: Cell<bool> = const { Cell::new(false) };
    static SINCE: Cell<Option<Instant>> = const { Cell::new(None) };
    static CYCLE: Cell<u64> = const { Cell::new(0) };
    static PARKED: RefCell<Option<executor::Parked>> = const { RefCell::new(None) };
}

pub fn begin() {
    SINCE.set(Some(Instant::now()));
    START.replace(Some(validation::Start::capture()));
}

pub fn restart() -> bool {
    AGAIN.replace(false)
}

pub(crate) fn enabled() -> bool {
    START.with_borrow(Option::is_some)
}

// --out-dir contributes to rustc's codegen identity even after path
// remapping. Give independent share builds the same *relative* directory
// under their own targets. Cargo can rebase fingerprints across checkouts,
// so never accept a moved, pre-existing or redirected target on faith.
pub(crate) fn shared_output(ws: &Workspace<'_>, name: &str, development: bool) -> Option<String> {
    use std::fs::{self, File};
    use std::io::Write;
    use std::path::{Component, Path};

    let ctx = ws.gctx();
    if ctx.get_env_os("SKYFORGE_INTERNAL_SESSION_SHARE") != Some("1".as_ref()) {
        return None;
    }
    let root = Path::new(ctx.get_env_os("SKYFORGE_INTERNAL_SOURCE")?);
    let target = ws.target_dir();
    if !root.is_absolute() || target.as_path_unlocked() != root.join("target/skyforge") {
        return None;
    }
    let manifest = ws.root_manifest();
    let relative = manifest.strip_prefix(root).ok()?;
    if !relative
        .components()
        .all(|c| matches!(c, Component::Normal(_)))
    {
        return None;
    }
    let mut hash = blake3::Hasher::new();
    if development {
        // All MSVC development profiles use one short parent. Preserve
        // the runtime and registry profile distinction in the leaf.
        hash.update(name.as_bytes()).update(&[0]);
    }
    let hash = hash
        .update(relative.as_os_str().as_encoded_bytes())
        .finalize();
    let suffix = format!("s-{}", &hash.to_hex()[..32]);
    let parent = target.join(if development { "skyforge-dev" } else { name });
    let dir = parent.as_path_unlocked().join(&suffix);
    let owner = dir.join(".skyforge-owner");
    let key = blake3::hash(manifest.as_os_str().as_encoded_bytes());
    parent.create_dir().ok()?;
    match fs::create_dir(&dir) {
        Ok(()) => File::create_new(&owner)
            .ok()?
            .write_all(key.as_bytes())
            .ok()?,
        Err(e) if e.kind() == io::ErrorKind::AlreadyExists => {
            if !dir.symlink_metadata().ok()?.is_dir() {
                return None;
            }
            let info = owner.symlink_metadata().ok()?;
            if !info.is_file()
                || info.len() != 32
                || fs::read(&owner).ok()?.as_slice() != key.as_bytes()
            {
                return None;
            }
        }
        Err(_) => return None,
    }
    validation::shared_target(&dir, &owner, key.as_bytes());
    Some(suffix)
}

pub(crate) fn since() -> Option<Instant> {
    SINCE.get()
}

// Let Cargo resolve the wrapper, including empty environment overrides and
// config-relative paths. Defer only sccache until the executor can distinguish
// an incremental crate from a cacheable compilation. Probes go to rustc.
pub(crate) fn defer_sccache(
    gctx: &crate::util::GlobalContext,
    wrapper: Option<&std::path::Path>,
) -> Result<bool> {
    let Some(wrapper) = wrapper else {
        return Ok(false);
    };
    if since().is_none() || gctx.get_env_os("SKYFORGE_SESSION_DRIVER") != Some("1".as_ref()) {
        return Ok(false);
    }
    let name = wrapper.file_name().and_then(|s| s.to_str()).unwrap_or("");
    let is_cache = if cfg!(windows) {
        name.eq_ignore_ascii_case("sccache.exe") || name.eq_ignore_ascii_case("sccache")
    } else {
        name == "sccache"
    };
    if !is_cache {
        return Ok(false);
    }
    // A missing configured tool should still be an error on all-local builds.
    let path = cargo_util::paths::resolve_executable(wrapper)?;
    ensure!(
        path.is_file()
            || (cfg!(windows)
                && path.extension().is_none()
                && path.with_extension("exe").is_file()),
        "missing sccache wrapper {}",
        wrapper.display()
    );
    Ok(true)
}

// The launcher owns the authoritative liveness check and idle deadline.
// A recent sibling marker is only a hint to give up idle workers. A stale
// hint can cost a compiler startup but cannot dispatch or cancel a build.
fn crowded(dir: &std::path::Path) -> bool {
    let Some(entries) = dir.parent().and_then(|root| root.read_dir().ok()) else {
        return false;
    };
    entries
        .flatten()
        .filter(|entry| entry.file_type().is_ok_and(|kind| kind.is_dir()))
        .filter(|entry| {
            std::fs::symlink_metadata(entry.path().join("alive"))
                .ok()
                .filter(|m| m.is_file())
                .and_then(|m| m.modified().ok())
                .and_then(|t| t.elapsed().ok())
                .is_some_and(|age| age < Duration::from_secs(5))
        })
        .nth(2)
        .is_some()
}

fn next(timeout: Duration, pool: &executor::Pool) -> Result<bool> {
    use mpsc::RecvTimeoutError;
    // Read only between invocations, while Cargo holds no target/cache lock.
    // A blocked read on timeout dies with this foreground process.
    let (tx, rx) = mpsc::sync_channel(1);
    if io::stdin().is_terminal() {
        eprintln!(
            "Press Enter to test again or q to exit ({}s idle).",
            timeout.as_secs()
        );
    }
    std::thread::Builder::new()
        .name("skyforge-input".into())
        .spawn(move || {
            let mut line = String::new();
            let read = io::stdin().lock().read_line(&mut line).map(|n| (n, line));
            let _ = tx.send(read);
        })?;
    // Keep the Cargo graph for ten seconds. With several active projects
    // release idle compilers earlier, while this thread is outside Cargo's
    // target and cache locks. The input thread can still accept a request.
    let mut watch = std::env::var_os("SKYFORGE_INTERNAL_READY").filter(|_| pool.has_workers());
    let started = Instant::now();
    let input = loop {
        let remaining = timeout.saturating_sub(started.elapsed());
        let interval = Duration::from_secs(2);
        if watch.is_none() || remaining <= interval {
            break rx.recv_timeout(remaining);
        }
        match rx.recv_timeout(interval) {
            Err(RecvTimeoutError::Timeout) => {
                if watch
                    .as_deref()
                    .is_some_and(|p| crowded(std::path::Path::new(p)))
                {
                    pool.release_workers();
                    watch = None;
                }
            }
            result => break result,
        }
    };
    match input {
        Ok(Ok((0, _))) | Err(RecvTimeoutError::Timeout) => Ok(false),
        Ok(Ok((_, line))) => match line.trim() {
            "" => Ok(true),
            "q" => Ok(false),
            _ => anyhow::bail!("expected Enter or q"),
        },
        Ok(Err(e)) => Err(e.into()),
        Err(e) => Err(e.into()),
    }
}

pub(crate) fn run<'gctx>(
    ws: &Workspace<'gctx>,
    options: &CompileOptions,
    test: impl Fn(Compilation<'gctx>) -> CliResult,
) -> CliResult {
    let gctx = ws.gctx();
    if gctx.get_env_os("SKYFORGE_SESSION_DRIVER").is_some() && gctx.build_config()?.rustc.is_some()
    {
        return Err(anyhow::anyhow!(
            "this project selects its own compiler; use ordinary Cargo or skyforge test"
        )
        .into());
    }
    let timeout = gctx
        .get_env("SKYFORGE_SESSION_IDLE")
        .ok()
        .map(|n| n.parse::<u64>())
        .transpose()
        .context("invalid SKYFORGE_SESSION_IDLE")?
        .unwrap_or(10);
    if !(1..=3600).contains(&timeout) {
        return Err(anyhow::anyhow!("SKYFORGE_SESSION_IDLE must be 1..=3600 seconds").into());
    }
    let trace = gctx.get_env_os("SKYFORGE_SESSION_TRACE") == Some("1".as_ref());
    let start = START.take().expect("session initialized");
    let interner = UnitInterner::new();
    let mut diagnostics = Some(crate::diagnostics::passes::emit_parse_diagnostics(
        ws,
        crate::diagnostics::rules::PARSE_PASS_RULES,
    )?);
    let bcx = ops::create_bcx(ws, options, &interner, None)?;
    // Never add --offline or --locked to a developer's command. Cargo may
    // need to consult the network or rewrite Cargo.lock. Only path-only
    // workspaces with a captured, unchanged lockfile can avoid resolution
    // without both flags. Check optional dependencies as well.
    let detached = std::env::var_os("SKYFORGE_INTERNAL_READY").is_some();
    let frozen = gctx.offline_flag().is_some() && gctx.locked_flag().is_some();
    let retain_graph = frozen
        || (detached
            && bcx
                .packages
                .package_ids()
                .all(|id| id.source_id().is_path())
            && ws.members().chain(bcx.packages.packages()).all(|pkg| {
                pkg.dependencies()
                    .iter()
                    .all(|dep| dep.source_id().is_path())
            }));
    let guard = start.and_then(|start| {
        ensure!(
            frozen || detached,
            "graph reuse needs --frozen or --offline --locked"
        );
        start.finish(&bcx)
    });
    if let Err(err) = &guard {
        eprintln!("skyforge: rebuilding graph on each request ({err:#})");
    } else if retain_graph {
        // A locked, offline graph already owns the selected packages. Cargo's
        // sparse index still holds the raw records for every other version.
        // Its in-memory invalidation leaves the on-disk cache intact. If a
        // later request needs resolution it starts with a fresh context.
        // Cargo keeps the canonical Git ID in the package map even when its
        // replacement is the default sparse registry.
        for (id, source) in bcx.packages.sources().iter() {
            let actual = source.replaced_source_id();
            if id.is_crates_io() && actual.is_crates_io() && actual.is_sparse() {
                source.invalidate_cache();
            }
        }
    }
    crate::workspace::gc::auto_gc(gctx);
    let mut pool = executor::Pool::new(&bcx, trace, guard.is_ok(), retain_graph)?;
    let mut server = PARKED.take().and_then(|idle| pool.resume(idle, bcx.jobs()));
    let pool = Arc::new(pool);
    let exec: Arc<dyn Executor> = pool.clone();
    let mut reuse = false;
    loop {
        let cycle = CYCLE.get() + 1;
        let begin = since().unwrap();
        let cache = gctx.acquire_package_cache_lock(CacheLockMode::Shared)?;
        let mut checks = validation::Checks::default();
        if reuse {
            // Shared protects unpacked sources from GC. Cargo updates can
            // still write the index and lockfile. Take their reader locks
            // in Cargo's mutate -> download -> lockfile order just for the
            // validity check. Peer sessions can validate concurrently.
            let validate = || -> Result<_> {
                let _index =
                    gctx.home()
                        .open_ro_shared(".package-cache", gctx, "registry index")?;
                let _lock = ws
                    .lock_root()
                    .open_ro_shared("Cargo.lock", gctx, "Cargo.lock file")?;
                guard.as_ref().unwrap().check()
            };
            match validate() {
                Ok(_) if !retain_graph => {
                    // Release Cargo's locks and rebuild the entire context.
                    // The new graph must qualify the same slots independently.
                    if let Some(server) = server.take() {
                        PARKED.replace(Some(pool.park(bcx.jobs(), server)));
                    }
                    AGAIN.set(true);
                    return Ok(());
                }
                Ok(outcome) => checks = outcome,
                Err(reason) => {
                    if trace {
                        eprintln!("skyforge: graph invalidated ({reason:#})");
                    }
                    AGAIN.set(true);
                    return Ok(());
                }
            }
        }
        let ready = begin.elapsed();
        let parsed = match diagnostics.take() {
            Some(first) => first,
            None => crate::diagnostics::passes::emit_parse_diagnostics(
                ws,
                crate::diagnostics::rules::PARSE_PASS_RULES,
            )?,
        };
        // The jobserver belongs to the session. A reused compiler must use
        // precisely the same token pool as new jobs from the current queue.
        let runner = BuildRunner::with_jobserver(&bcx, server.as_ref())?;
        server.get_or_insert_with(|| runner.jobserver.clone());
        let compilation = runner.compile(&exec)?;
        let (candidates, registry_hits, registry_stores, registry_waits) = pool.registry.finish();
        let [
            cgu_runs,
            cgu_seeds,
            cgu_stores,
            cgu_busy,
            cgu_objects,
            cgu_reused,
        ] = pool.registry.finish_codegen();
        drop(cache);
        if gctx.warning_handling()? == WarningHandling::Deny
            && compilation.lint_warning_count + parsed.lint_warning_count > 0
        {
            return Err(anyhow::anyhow!("warnings are denied by build.warnings").into());
        }
        let built = begin.elapsed();
        test(compilation)?;
        CYCLE.set(cycle);
        io::stdout().flush().context("flushing test output")?;
        if trace {
            let (spawns, hits, dispatched) = pool.counts();
            let fallback = dispatched - registry_hits;
            let cache_paths = pool.cache_paths();
            eprintln!(
                "skyforge: session cycle={cycle} graph_hit={} units={} prepare_us={} build_us={} test_us={} spawned={spawns} reused={hits} fallback={fallback} cache_paths={cache_paths} registry_candidates={candidates} registry_hits={registry_hits} registry_stores={registry_stores} registry_waits={registry_waits} cgu_runs={cgu_runs} cgu_seeds={cgu_seeds} cgu_stores={cgu_stores} cgu_busy={cgu_busy} cgu_objects={cgu_objects} cgu_reused={cgu_reused} validator={} validated_peer={} driver_guard={}",
                u8::from(reuse),
                bcx.unit_graph.len(),
                ready.as_micros(),
                (built - ready).as_micros(),
                (begin.elapsed() - built).as_micros(),
                u8::from(checks.leader),
                u8::from(checks.peer),
                u8::from(checks.driver),
            );
        }
        if let Some(dir) = std::env::var_os("SKYFORGE_INTERNAL_READY") {
            // Separate channel: diagnostics are never a success signal.
            io::stderr()
                .flush()
                .context("flushing session diagnostics")?;
            std::fs::File::create_new(std::path::Path::new(&dir).join("complete"))?;
        } else {
            eprintln!("skyforge: ready cycle={cycle}");
        }
        if std::env::var_os("SKYFORGE_INTERNAL_ONCE").is_some() {
            return Ok(());
        }
        // With neither a reusable graph nor a worker to transfer there
        // is no reason to keep this graph resident or take Cargo's index
        // and lockfile locks again to validate it before discarding it.
        if guard.is_err() || (!retain_graph && !pool.has_workers()) {
            drop(guard);
            drop(bcx);
            drop(interner);
            drop(server);
            if next(Duration::from_secs(timeout), &pool)? {
                SINCE.set(Some(Instant::now()));
                AGAIN.set(true);
            }
            return Ok(());
        }
        if !next(Duration::from_secs(timeout), &pool)? {
            return Ok(());
        }
        SINCE.set(Some(Instant::now()));
        // Workers can retire during the wait. Validate the old graph
        // before parking any survivor for the new resolution.
        if !retain_graph && !pool.has_workers() {
            AGAIN.set(true);
            return Ok(());
        }
        reuse = true;
    }
}
