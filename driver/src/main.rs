#![feature(rustc_private)]
#![deny(unsafe_code)]

extern crate rustc_attr_ir;
extern crate rustc_codegen_ssa;
extern crate rustc_data_structures;
extern crate rustc_driver;
extern crate rustc_interface;
extern crate rustc_metadata;
extern crate rustc_middle;
extern crate rustc_session;
extern crate rustc_span;
extern crate rustc_structures;
extern crate rustc_symbol_mangling;
extern crate rustc_target;
#[cfg(skyforge_partition)]
extern crate sf_rustc_monomorphize;

use rustc_codegen_ssa::{traits::CodegenBackend, CompiledModules, CrateInfo, TargetConfig};
use rustc_driver::{Callbacks, Compilation};
use rustc_interface::interface::{Compiler, Config};
use rustc_metadata::{creader::MetadataLoaderDyn, EncodedMetadata};
use rustc_middle::{dep_graph::WorkProductMap, ty::TyCtxt, util::Providers};
use rustc_session::{
    config::{OutputFilenames, PrintRequest},
    CodegenBackendInit, EarlyDiagCtxt, EarlySession, IncrCompSession, Session,
};
use rustc_structures::CrateType;

mod cpu;
mod functions;
mod inputs;
mod link;
#[path = "../../src/protocol.rs"]
mod protocol;
mod queries;
mod registry;
mod semantic;
mod worker;

use std::{
    any::Any,
    env, io,
    net::{Ipv4Addr, TcpStream},
    process::ExitCode,
    sync::Arc,
    time::Instant,
};

fn link_slot(token: &str) -> io::Result<TcpStream> {
    let invalid = || io::Error::other("invalid link lease");
    let (port, owner) = token.split_once(':').ok_or_else(invalid)?;
    let port = port.parse::<u16>().map_err(|_| invalid())?;
    let owner = owner.parse::<u64>().map_err(|_| invalid())?;
    let mut s =
        TcpStream::connect_timeout(&(Ipv4Addr::LOCALHOST, port).into(), protocol::HANDSHAKE)?;
    s.set_read_timeout(Some(protocol::HANDSHAKE))?;
    s.set_write_timeout(Some(protocol::HANDSHAKE))?;
    s.set_nodelay(true)?;
    protocol::request(&mut s, b'P', owner, 0)?;
    protocol::wait_for_grant(&mut s)?;
    Ok(s)
}

fn acquire_link(token: Option<&str>) -> Option<TcpStream> {
    link_slot(token?).map(Some).unwrap_or_else(|e| {
        if env::var_os("SKYFORGE_STRICT").as_deref() == Some("1".as_ref()) {
            eprintln!("skyforge: link scheduling failed: {e}");
            std::process::exit(1);
        }
        eprintln!("skyforge: {e}, continuing without link scheduling");
        None
    })
}

fn job_cap(key: &str, config: &Config) -> Option<usize> {
    let value = env::var_os(key)?;
    match value.to_str().and_then(|v| v.parse::<u8>().ok()) {
        Some(n) if n > 0 => Some(usize::from(n)),
        _ => EarlyDiagCtxt::new(config.opts.error_format)
            .early_fatal(format!("{key} must be in 1..=255")),
    }
}

// Restrict the extra scheduling hint to repeated optimized test links in
// native MSVC sessions. A previous image says nothing about freshness.
// Rustc must still validate the whole incremental cache and relink.
fn warm_backend_cap(config: &Config) -> Option<usize> {
    use rustc_session::config::{OptLevel, OutputType};
    let opts = &config.opts;
    if !cfg!(all(windows, target_env = "msvc", target_arch = "x86_64"))
        || !opts.test
        || opts.incremental.is_none()
        || opts.optimize == OptLevel::No
        || config.output_file.is_some()
        || !opts.output_types.contains_key(&OutputType::Exe)
        || opts.target_triple.to_string() != "x86_64-pc-windows-msvc"
        || env::var_os("SKYFORGE_SESSION_DRIVER").as_deref() != Some("1".as_ref())
    {
        return None;
    }
    let name = opts.crate_name.as_deref()?;
    let hash = opts.cg.extra_filename.strip_prefix('-')?;
    if hash.is_empty()
        || !hash.bytes().all(|b| b.is_ascii_hexdigit())
        || !name.bytes().all(|b| b.is_ascii_alphanumeric() || b == b'_')
    {
        return None;
    }
    config
        .output_dir
        .as_ref()?
        .join(format!("{name}-{hash}.exe"))
        .is_file()
        .then_some(2)
}

struct Driver {
    #[cfg(skyforge_shared)]
    remap_cwd: bool,
    inputs: Option<Arc<inputs::Stats>>,
    checkpoint: Option<Arc<semantic::Checkpoint>>,
    reusable: bool,
    link: Option<String>,
    frontend_leader: Option<Arc<std::fs::File>>,
    custom_slot: Option<TcpStream>,
    start: Instant,
    expanded: Option<Instant>,
    trace: bool,
}

#[cfg(skyforge_partition)]
fn install_partition(sess: &rustc_session::Session, providers: &mut rustc_middle::util::Providers) {
    if sess.opts.test
        && sess.opts.incremental.is_some()
        && env::var_os("SKYFORGE_CGU_GROUPS").as_deref() != Some("off".as_ref())
    {
        let mut local = *providers;
        sf_rustc_monomorphize::provide(&mut local);
        providers.queries.collect_and_partition_mono_items =
            local.queries.collect_and_partition_mono_items;
    }
}

impl Callbacks for Driver {
    fn config(&mut self, config: &mut Config) {
        rustc_driver::TimePassesCallbacks::default().config(config);
        #[cfg(skyforge_shared)]
        if self.remap_cwd {
            // rustc already mapped the working directory while parsing the
            // command. Use the equivalent cwd-only mapping for fingerprints.
            if let [(from, to)] = config.opts.remap_path_prefix.as_slice() {
                if env::current_dir().as_ref().ok() == Some(from)
                    && to == std::path::Path::new("/skyforge/src")
                    && config.opts.unstable_opts.remap_cwd_prefix.is_none()
                {
                    config.opts.unstable_opts.remap_cwd_prefix = Some(to.clone());
                    config.opts.remap_path_prefix.clear();
                }
            }
        }
        registry::configure(config);
        // Leave custom backends alone.
        if config.opts.unstable_opts.codegen_backend.is_some() {
            self.custom_slot = acquire_link(self.link.as_deref());
            return;
        }
        if config.opts.test && config.opts.incremental.is_some() {
            if env::var_os("SKYFORGE_TIME_PASSES").as_deref() == Some("1".as_ref()) {
                config.opts.unstable_opts.time_passes = true;
                config.opts.unstable_opts.time_passes_format =
                    rustc_data_structures::profiling::TimePassesFormat::Json;
            }
            if let Some(path) = env::var_os("SKYFORGE_SELF_PROFILE") {
                config.opts.unstable_opts.self_profile =
                    rustc_session::config::SwitchWithOptPath::Enabled(Some(path.into()));
            }
            if let Some(count) = job_cap("SKYFORGE_FRONTEND_JOBS", config) {
                config.opts.jobs.frontend =
                    std::num::NonZeroUsize::new(count).filter(|_| count > 1);
            }
        }
        // The pinned compiler represents --jobs-backend=1 with None.
        // Preserve a lower user limit, including a synchronous backend.
        let explicit_cap = job_cap("SKYFORGE_BACKEND_JOBS", config);
        let warm = if explicit_cap.is_none() {
            warm_backend_cap(config)
        } else {
            None
        };
        if let Some(cap) = explicit_cap.or(warm) {
            if config
                .opts
                .jobs
                .backend
                .is_some_and(|jobs| jobs.get() > cap)
            {
                config.opts.jobs.backend = std::num::NonZeroUsize::new(cap).filter(|_| cap > 1);
            }
        }
        let select_lld = cfg!(all(windows, target_env = "msvc"))
            && env::var_os("SKYFORGE_RUST_LLD").as_deref() == Some(std::ffi::OsStr::new("1"))
            && config.opts.cg.linker.is_none()
            && config.opts.cg.linker_flavor.is_none()
            && config
                .opts
                .target_triple
                .to_string()
                .ends_with("-windows-msvc");
        // Preserve the same test runtime and incremental identity when
        // comparing linkers. Explicit project linker settings still win.
        let incremental_link = link::configure(config, self.trace, select_lld);
        // The split runtime registers both providers together. Leave
        // unrelated overrides alone when another backend owns the hook.
        #[cfg(skyforge_partition)]
        if config.opts.test
            && config.opts.incremental.is_some()
            && config.override_queries.is_none()
        {
            config.override_queries = Some(install_partition);
        }
        if select_lld {
            config.opts.cg.linker = Some("rust-lld".into());
        }
        // Linux already uses the compiler's ELF LLD through cc. Keep that
        // driver for CRT selection, native libraries and target arguments.
        let elf = cfg!(target_os = "linux")
            && config.opts.target_triple.to_string() == "x86_64-unknown-linux-gnu"
            && config.opts.test
            && config.opts.incremental.is_some()
            && config.opts.cg.linker.is_none()
            && config.opts.cg.linker_flavor.is_none()
            && config.opts.cg.linker_features == Default::default()
            && config.opts.cg.link_args.is_empty()
            && config.opts.unstable_opts.pre_link_args.is_empty();
        if elf && env::var_os("SKYFORGE_MOLD").as_deref() == Some("1".as_ref()) {
            // The user link args follow rustc's default -fuse-ld=lld.
            config.opts.cg.link_args.push("-fuse-ld=mold".into());
        } else if select_lld || elf {
            if let Some(cap) = job_cap("SKYFORGE_LLD_JOBS", config) {
                use rustc_session::config::LinkerJobs;
                let jobs = &mut config.opts.jobs.linker;
                if !matches!(jobs, LinkerJobs::Explicit(n) if n.get() <= cap) {
                    *jobs = LinkerJobs::Explicit(std::num::NonZeroUsize::new(cap).unwrap());
                }
            }
        }
        self.checkpoint = semantic::Checkpoint::prepare(config, self.trace).map(Arc::new);
        if self.checkpoint.is_none() {
            self.frontend_leader.take();
        }
        let handoff = self
            .frontend_leader
            .as_ref()
            .zip(self.checkpoint.as_ref())
            .filter(|_| {
                env::var_os("SKYFORGE_FRONTEND_HANDOFF").as_deref() != Some("late".as_ref())
            })
            .map(|(lock, checkpoint)| (lock.clone(), checkpoint.clone()));
        let trace = self.trace;
        if trace {
            eprintln!(
                "skyforge: backend frontend_jobs={} backend_jobs={} rust_lld={} warm_cap={}",
                config.opts.jobs.frontend.map_or(1, usize::from),
                config.opts.jobs.backend.map_or(1, usize::from),
                u8::from(select_lld),
                warm.unwrap_or_default()
            );
        }
        let link = self.link.take();
        let inputs = self.inputs.clone();
        if let Some(stats) = &inputs {
            if config.file_loader.is_none() {
                config.file_loader = Some(Box::new(inputs::Sources(stats.clone())));
            }
        }
        config.make_codegen_backend = Some(Box::new(move |sess| {
            let dcx = EarlyDiagCtxt::new(sess.opts.error_format);
            let inner = rustc_interface::util::get_codegen_backend(
                &dcx,
                &sess.opts.sysroot,
                None,
                &sess.target,
            );
            Box::new(Backend {
                inputs,
                inner,
                trace,
                link,
                incremental_link,
                handoff,
            })
        }));
    }

    fn after_expansion<'tcx>(&mut self, _: &Compiler, _: TyCtxt<'tcx>) -> Compilation {
        self.expanded = Some(Instant::now());
        if self.trace {
            cpu::report("expanded");
        }
        Compilation::Continue
    }

    fn after_analysis<'tcx>(&mut self, _: &Compiler, tcx: TyCtxt<'tcx>) -> Compilation {
        if self.reusable {
            // creader assigns MacrosOnly to proc macros, including transitive
            // ones. rustc deliberately never unloads those libraries. Do not
            // let their statics or file locks outlive this invocation.
            self.reusable = !tcx
                .crates(())
                .iter()
                .any(|&krate| tcx.crate_dep_kind(krate).macros_only());
        }
        if let Some(state) = &self.checkpoint {
            state.observe(tcx);
        }
        if self.trace {
            cpu::report("analyzed");
            if let Some(expanded) = self.expanded {
                eprintln!(
                    "skyforge: frontend through_expansion_us={} analysis_us={}",
                    expanded.duration_since(self.start).as_micros(),
                    expanded.elapsed().as_micros()
                );
            }
            queries::report(tcx);
            if let Some(data) = tcx.dep_graph.data() {
                eprintln!(
                    "skyforge: incremental prior_sessions={} previous_products={}",
                    data.session_count(),
                    tcx.dep_graph.previous_work_products().len()
                );
            }
        }
        Compilation::Continue
    }
}

struct Backend {
    inputs: Option<Arc<inputs::Stats>>,
    incremental_link: bool,
    link: Option<String>,
    inner: Box<dyn CodegenBackend>,
    trace: bool,
    handoff: Option<(Arc<std::fs::File>, Arc<semantic::Checkpoint>)>,
}

impl CodegenBackend for Backend {
    fn name(&self) -> &'static str {
        self.inner.name()
    }
    fn init(&mut self, sess: &EarlySession) -> CodegenBackendInit {
        self.inner.init(sess)
    }
    fn print(&self, req: &PrintRequest, out: &mut String, sess: &Session) {
        self.inner.print(req, out, sess)
    }
    fn target_config(&self, sess: &EarlySession) -> TargetConfig {
        self.inner.target_config(sess)
    }
    fn supported_crate_types(&self, sess: &Session) -> Vec<CrateType> {
        self.inner.supported_crate_types(sess)
    }
    fn print_passes(&self) {
        self.inner.print_passes()
    }
    fn print_version(&self) {
        self.inner.print_version()
    }
    fn has_zstd(&self) -> bool {
        self.inner.has_zstd()
    }
    fn has_mnemonic(&self, sess: &Session, mnemonic: &str) -> bool {
        self.inner.has_mnemonic(sess, mnemonic)
    }
    fn metadata_loader(&self) -> Box<MetadataLoaderDyn> {
        let loader = self.inner.metadata_loader();
        match &self.inputs {
            Some(stats) => Box::new(inputs::Metadata(stats.clone(), loader)),
            None => loader,
        }
    }
    fn provide(&self, providers: &mut Providers) {
        self.inner.provide(providers);
        // A prepared test's override_queries callback replaces this legacy
        // provider after backend setup. Other crates can still opt in.
        if self.name() == "llvm"
            && env::var_os("SKYFORGE_FUNCTIONS").as_deref() == Some("1".as_ref())
        {
            functions::install(&mut providers.queries);
        }
        if self.trace {
            queries::install(&mut providers.queries);
        }
    }
    fn target_cpu(&self, sess: &Session) -> String {
        self.inner.target_cpu(sess)
    }
    fn print_pass_timings(&self) {
        self.inner.print_pass_timings()
    }
    fn print_statistics(&self) {
        self.inner.print_statistics()
    }
    fn print_statistics_json(&self) -> String {
        self.inner.print_statistics_json()
    }

    fn codegen_crate<'tcx>(&self, tcx: TyCtxt<'tcx>) -> Box<dyn Any> {
        let start = Instant::now();
        let result = self.inner.codegen_crate(tcx);
        registry::attest(tcx);
        if self.trace {
            cpu::report("submitted");
            eprintln!(
                "skyforge: backend submit_us={}",
                start.elapsed().as_micros()
            );
            queries::report(tcx);
            // LLVM already requested this partition. Observe colors after submission,
            // without rerunning determine_cgu_reuse or marking any nodes green.
            if self.name() == "llvm" && tcx.dep_graph.is_fully_enabled() {
                tcx.dep_graph.with_ignore(|| {
                    let units = tcx.collect_and_partition_mono_items(()).codegen_units;
                    let green = units
                        .iter()
                        .filter(|unit| tcx.dep_graph.is_green(&unit.codegen_dep_node(tcx)))
                        .count();
                    eprintln!("skyforge: backend cgus={} green_cgus={green}", units.len());
                });
            }
        }
        result
    }

    fn join_codegen(
        &self,
        work: Box<dyn Any>,
        sess: &Session,
        incr: Option<&IncrCompSession>,
        outputs: &OutputFilenames,
        info: &CrateInfo,
    ) -> (CompiledModules, WorkProductMap) {
        let start = Instant::now();
        let result = self.inner.join_codegen(work, sess, incr, outputs, info);
        if self.trace {
            cpu::report("joined");
            eprintln!(
                "skyforge: backend join_us={} modules={} current_products={}",
                start.elapsed().as_micros(),
                result.0.modules.len(),
                result.1.len()
            );
        }
        result
    }

    fn link(
        &self,
        sess: &Session,
        modules: CompiledModules,
        mut info: CrateInfo,
        metadata: EncodedMetadata,
        outputs: &OutputFilenames,
    ) {
        if self.trace {
            cpu::report("prelink");
        }
        // The pinned rustc_interface::queries::Linker finalizes the
        // incremental directory *before* entering this method. No working
        // directory or native product is visible to a waiting compiler.
        if let Some((lock, state)) = &self.handoff {
            if sess.dcx().has_errors_or_delayed_bugs().is_none() {
                if let Err(e) = state.publish(self.trace) {
                    eprintln!("skyforge: semantic handoff failed: {e}");
                } else if self.trace {
                    eprintln!("skyforge: frontend handoff=prelink");
                }
            }
            let _ = lock.unlock();
        }
        let start = Instant::now();
        let slot = acquire_link(self.link.as_deref());
        let linking = Instant::now();
        #[cfg(all(windows, target_env = "msvc", target_arch = "x86_64"))]
        if sess.opts.test && env::var_os("SKYFORGE_TEST_RUNTIME").as_deref() == Some("1".as_ref()) {
            link::runtime::attach(&mut info);
        }
        let modules = if self.incremental_link {
            link::prepare(sess, modules, &mut info, self.trace)
        } else {
            modules
        };
        self.inner.link(sess, modules, info, metadata, outputs);
        if self.trace {
            eprintln!(
                "skyforge: backend phase_slot={} link_wait_us={} link_us={}",
                u8::from(slot.is_some()),
                linking.duration_since(start).as_micros(),
                linking.elapsed().as_micros()
            );
        }
    }
}

fn main() -> ExitCode {
    if let Some(code) = registry::prepare() {
        return code;
    }
    let dcx = EarlyDiagCtxt::new(Default::default());
    let mut args = rustc_driver::args::raw_args(&dcx);
    let worker = args.get(1).is_some_and(|s| s == "--skyforge-worker-v1");
    if worker {
        args.remove(1);
    }
    // Capture this before setting the recursion guard. Every
    // request must take its own lease, and none may hold one while idle.
    let native = env::var_os("SKYFORGE_NATIVE_SCHEDULE").as_deref() == Some("1".as_ref())
        && env::var_os("SKYFORGE_IN_COMPILER").is_none();
    if native {
        // Before compiler threads start, keep a compiler spawned by a
        // proc macro from waiting on its parent's last available slot.
        env::set_var("SKYFORGE_IN_COMPILER", "1");
    }
    rustc_driver::init_rustc_env_logger(&dcx);
    rustc_driver::install_ice_hook(rustc_driver::DEFAULT_BUG_REPORT_URL, |_| ());
    rustc_driver::install_ctrlc_handler();
    if worker {
        return worker::serve(&args, native).unwrap_or(ExitCode::FAILURE);
    }
    let link = args
        .get(1)
        .and_then(|v| v.strip_prefix("--skyforge-link="))
        .map(str::to_owned);
    if link.is_some() {
        args.remove(1);
    }
    compile(&args, link, native, false).0
}

fn compile(
    args: &[String],
    mut link: Option<String>,
    native: bool,
    reusable: bool,
) -> (ExitCode, bool) {
    // A wrapper-managed invocation already owns a lease. Never queue it twice.
    let trace = env::var_os("SKYFORGE_TRACE").is_some();
    // Wait before acquiring a scheduling lease. A waiting compiler must
    // never consume a slot needed by the producer or its final link.
    let frontend_leader = if link.is_none() {
        semantic::elect(args, trace).map(Arc::new)
    } else {
        None
    };
    let mut lease = None;
    #[cfg(skyforge_shared)]
    let mut history = if native && link.is_none() {
        match cargo_skyforge::SessionHistory::prepare(args) {
            Ok(plan) => plan,
            Err(e) => {
                eprintln!("skyforge: shared session preparation failed: {e}");
                return (ExitCode::FAILURE, false);
            }
        }
    } else {
        None
    };
    if native && link.is_none() {
        let admission = trace.then(Instant::now);
        #[cfg(skyforge_shared)]
        let key = history.as_ref().map_or(0, |p| p.cold_key());
        #[cfg(not(skyforge_shared))]
        let key = 0;
        match cargo_skyforge::native_lease_for(&args[1..], key) {
            Ok(Some((slot, token))) => {
                if let Some(start) = admission {
                    eprintln!(
                        "skyforge: measurements admission_us={}",
                        start.elapsed().as_micros()
                    );
                }
                lease = Some(slot);
                link = token;
            }
            Ok(None) => {}
            Err(e) => {
                eprintln!("skyforge: compiler admission failed: {e}");
                return (ExitCode::FAILURE, false);
            }
        }
    }
    #[cfg(skyforge_shared)]
    let routed;
    #[cfg(skyforge_shared)]
    let (args, remap_cwd) = if let Some(plan) = &mut history {
        let remap;
        (routed, remap) = match plan.admit(&args[0]) {
            Ok(prepared) => prepared,
            Err(e) => {
                eprintln!("skyforge: shared session admission failed: {e}");
                return (ExitCode::FAILURE, false);
            }
        };
        (routed.as_slice(), remap)
    } else if args.get(1).is_some_and(|s| s == "--skyforge-remap-cwd") {
        routed = args[..1]
            .iter()
            .chain(&args[2..])
            .cloned()
            .collect::<Vec<_>>();
        (routed.as_slice(), true)
    } else {
        (args, false)
    };
    let mut driver = Driver {
        #[cfg(skyforge_shared)]
        remap_cwd,
        inputs: trace.then(Arc::default),
        checkpoint: None,
        reusable,
        frontend_leader,
        link,
        start: Instant::now(),
        custom_slot: None,
        expanded: None,
        trace,
    };
    if trace {
        cpu::report("start");
    }
    let code = rustc_driver::catch_with_exit_code(|| rustc_driver::run_compiler(args, &mut driver));
    if trace {
        cpu::report("end");
        eprintln!(
            "skyforge: compiler request_us={} worker={}",
            driver.start.elapsed().as_micros(),
            u8::from(reusable)
        );
    }
    if let Some(inputs) = driver.inputs {
        inputs.report();
    }
    if code == ExitCode::SUCCESS {
        if let Some(state) = driver.checkpoint {
            if let Err(e) = state.publish(driver.trace) {
                eprintln!("skyforge: semantic publication failed: {e}");
            }
        }
    }
    #[cfg(skyforge_shared)]
    if let Some(plan) = history {
        plan.finish(code == ExitCode::SUCCESS);
    }
    drop(lease);
    (code, driver.reusable)
}
