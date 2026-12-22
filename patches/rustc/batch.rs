//! Batch only the post-ThinLTO copies requested by the pinned LLVM backend.
//! The compiler still selects, hashes and optimizes all real modules. The
//! worker-exit path retires on any error, including incomplete LTO joins.
#[path = "audit.rs"]
mod audit;
extern crate rustc_ast;
extern crate rustc_codegen_llvm;
extern crate rustc_errors;
#[cfg(skyforge_bitcode)]
extern crate rustc_fs_util;
#[cfg(skyforge_bitcode)]
#[path = "bitcode.rs"]
mod bitcode;
use rustc_ast::expand::allocator::AllocatorMethod;
use rustc_codegen_llvm::LlvmCodegenBackend as Llvm;
use rustc_codegen_ssa::{
    back::{
        lto::{SerializedModule, ThinModule, ThinShared},
        write::{
            CodegenContext, EmitObj, FatLtoInput, ModuleConfig, OngoingCodegen, SharedEmitter,
            TargetMachineFactoryFn, ThinLtoInput,
        },
    },
    traits::{ExtraBackendMethods, ModuleBufferMethods, WriteBackendMethods},
    CompiledModule, CompiledModules, CrateInfo, ModuleCodegen, ModuleKind,
};
use rustc_data_structures::profiling::SelfProfilerRef;
use rustc_errors::DiagCtxtHandle;
use rustc_interface::{phases, stage};
use rustc_middle::{
    dep_graph::{WorkProduct, WorkProductId, WorkProductMap},
    ty::TyCtxt,
};
use rustc_session::{
    config::{self, OutputFilenames, OutputType},
    IncrCompSession, Session,
};
use rustc_span::Symbol;
use std::{
    any::Any,
    env,
    ffi::CString,
    fs, io,
    path::{Path, PathBuf},
    sync::{
        atomic::{AtomicUsize, Ordering},
        Arc, Mutex, OnceLock,
    },
    time::Instant,
};

#[derive(Clone)]
struct Batch(Llvm);

// Used only by the pinned submit_pre_lto_module_to_llvm monomorphization
// in the isolated driver. Its success arm ignores the LinkOrCopy value.
#[cfg(skyforge_bitcode)]
#[allow(dead_code)]
#[inline(never)]
fn skyforge_bitcode_copy(from: &PathBuf, to: &PathBuf) -> io::Result<rustc_fs_util::LinkOrCopy> {
    if bitcode::submit(from, to) {
        Ok(rustc_fs_util::LinkOrCopy::Link)
    } else {
        rustc_fs_util::link_or_copy(from, to)
    }
}

// ThinLocal can run on the coordinator, Thin on the join thread. Neither
// static method gets a backend instance. Hand over one plan per compilation
// and hold the process-local lock only while installing or taking the plan.
// A session worker runs one compiler invocation at a time.
static COPY: Mutex<Option<Arc<Plan>>> = Mutex::new(None);

const CHUNK: usize = 8;

enum Prepared {
    Temporary(PathBuf),
    Journal(PathBuf),
    Kept(stage::kept::Input),
    Slot(stage::kept::Source),
}

struct Plan {
    jobs: Vec<WorkProduct>,
    old: PathBuf,
    store: Option<PathBuf>,
    outputs: Arc<OutputFilenames>,
    after: bool,
    next: AtomicUsize,
    done: AtomicUsize,
    started: Instant,
    error: OnceLock<io::Error>,
    fresh: std::collections::BTreeSet<String>,
    refreshed: std::collections::BTreeSet<String>,
    journal: bool,
    slots: bool,
    bound: Vec<bool>,
    direct: Option<Vec<OnceLock<Prepared>>>,
    pool: Option<stage::kept::Pool>,
    scratch: bool,
}

impl Plan {
    fn ordinary(&self, source: &Path, name: &str) -> io::Result<PathBuf> {
        let dest = self.outputs.temp_path_for_cgu(OutputType::Object, name);
        if self.refreshed.contains(name) {
            // Only the native linker input is private. Never change
            // the mtime of a hard link into the incremental session.
            copy_private(source, &dest)?;
        } else {
            copy(source, &dest)?;
        }
        Ok(dest)
    }

    fn prepare(&self, index: usize, source: &Path, name: &str) -> io::Result<Prepared> {
        // Defer every slot until the complete layout is known. The
        // symbol and import helpers need only a reserved filename.
        if self.slots {
            return stage::kept::Source::read(source, name).map(Prepared::Slot);
        }
        let candidate = self.pool.as_ref();
        if let Some(pool) = candidate.filter(|p| p.borrowed()) {
            return match pool.selected(source) {
                Some(pin) => Ok(Prepared::Kept(pin)),
                None => self.ordinary(source, name).map(Prepared::Journal),
            };
        }
        if self.journal && (candidate.is_none() || self.bound[index]) {
            return self.ordinary(source, name).map(Prepared::Journal);
        }
        let (mut guard, digest) = stage::digest_name(source, name)?;
        // A read-only hardlink would also be read-only under the output
        // name. Never try to change the attributes of a cached object.
        if guard.meta.permissions().readonly() {
            let dest = if self.journal {
                self.outputs.temp_path_for_cgu(OutputType::Object, name)
            } else {
                stage::compact_digest(self.outputs.temp_path_for_cgu(OutputType::Object, &digest))
            };
            copy_private(source, &dest)?;
            return Ok(if self.journal {
                Prepared::Journal(dest)
            } else {
                Prepared::Temporary(dest)
            });
        }
        if let Some(pin) = candidate.and_then(|pool| pool.pin(&guard, source, name, &digest)) {
            return Ok(Prepared::Kept(pin));
        }
        if self.journal {
            return self.ordinary(source, name).map(Prepared::Journal);
        }
        let dest =
            stage::compact_digest(self.outputs.temp_path_for_cgu(OutputType::Object, &digest));
        if self.scratch {
            scratch_input(&mut guard, &dest)?;
        } else {
            copy_writable(source, &dest)?;
        }
        Ok(Prepared::Temporary(dest))
    }

    fn materialize(&self, index: usize, wp: &WorkProduct) -> io::Result<()> {
        let name = &wp.saved_files["o"];
        let source = self.old.join(name);
        if let Some(slots) = &self.direct {
            let ready = self.prepare(index, &source, &wp.cgu_name)?;
            assert!(slots[index].set(ready).is_ok(), "duplicated copy job");
        } else {
            self.ordinary(&source, &wp.cgu_name)?;
        }
        if let Some(store) = &self.store {
            copy(&source, &store.join(name))?;
        }
        Ok(())
    }

    // Reserve disjoint chunks without locking or creating any new threads.
    // Only the first IO error is needed to fail the entire compilation.
    fn run(&self) {
        let timer = phases::task();
        let mut completed = 0;
        loop {
            let start = self.next.fetch_add(CHUNK, Ordering::Relaxed);
            if start >= self.jobs.len() || self.error.get().is_some() {
                break;
            }
            let slice = &self.jobs[start..self.jobs.len().min(start + CHUNK)];
            for (offset, wp) in slice.iter().enumerate() {
                if let Err(e) = phases::timed("object", || self.materialize(start + offset, wp)) {
                    let _ = self.error.set(e);
                    return;
                }
            }
            self.done.fetch_add(slice.len(), Ordering::Relaxed);
            completed += slice.len();
        }
        phases::finish(timer, "materialize", completed);
    }
}

fn batching() -> bool {
    matches!(
        env::var("SKYFORGE_BATCH_CGU").as_deref(),
        Ok("after" | "overlap" | "fused" | "scratch" | "retain" | "slots" | "borrow")
    )
}

fn feedback() -> bool {
    matches!(
        env::var("SKYFORGE_CGU_GROUPS").as_deref(),
        Ok("feedback" | "pool")
    )
}

pub(super) fn eligible(tcx: TyCtxt<'_>) -> bool {
    let opts = &tcx.sess.opts;
    (batching() || ((feedback() || audit::enabled()) && tcx.sess.lto() == config::Lto::ThinLocal))
        && opts.test
        && (env::var("SKYFORGE_BATCH_CGU").as_deref() != Ok("borrow")
            || (opts.unstable_opts.link_native_libraries
                && opts.debuginfo == config::DebugInfo::None
                && opts.cg.linker.is_none()
                && opts.cg.linker_flavor.is_none()
                && opts.cg.linker_features == Default::default()
                && opts.cg.link_args.is_empty()
                && !opts.unstable_opts.export_executable_symbols
                && opts.unstable_opts.sanitizer.is_empty()
                && opts.unstable_opts.pre_link_args.is_empty()
                && opts.unstable_opts.temps_dir.is_none()
                && env::var_os("SKYFORGE_RUST_LLD").is_none()
                && env::var_os("SKYFORGE_MSVC_INCREMENTAL").is_none()
                && env::var_os("LINK").is_none()
                && env::var_os("_LINK_").is_none()))
        && (!matches!(
            env::var("SKYFORGE_BATCH_CGU").as_deref(),
            Ok("retain" | "slots")
        ) || opts.unstable_opts.link_native_libraries)
        && opts.incremental.is_some()
        && matches!(tcx.sess.lto(), config::Lto::ThinLocal | config::Lto::Thin)
        && !opts.cg.save_temps
        && !opts.cg.linker_plugin_lto.enabled()
        && !opts.unstable_opts.llvm_time_trace
        && !opts.unstable_opts.disable_incr_comp_backend_caching
        && !opts.unstable_opts.no_link
        && opts.unstable_opts.offload.is_empty()
        && opts.target_triple.to_string() == "x86_64-pc-windows-msvc"
        && opts.output_types.contains_key(&OutputType::Exe)
        && opts
            .output_types
            .iter()
            .all(|(k, p)| p.is_none() && matches!(k, OutputType::Exe | OutputType::DepInfo))
        && (!tcx.dep_graph.previous_work_products().is_empty() || audit::enabled())
}

#[allow(unsafe_code)]
pub(super) fn start(tcx: TyCtxt<'_>) -> Box<dyn Any> {
    assert!(COPY.lock().unwrap().is_none());
    audit::begin(tcx);
    crate::lowering::report(tcx);
    let boxed = Llvm::new();
    let raw = Box::into_raw(boxed).cast::<Llvm>();
    // SAFETY: build_experiment.py pins the compiler revision and checks
    // the exact implementation of LlvmCodegenBackend::new. It unsizes a
    // Box<LlvmCodegenBackend> to Box<dyn CodegenBackend>. Strip only the
    // vtable metadata from that allocation and recover ownership once.
    // No external backend instance is accepted here.
    let backend = unsafe { *Box::from_raw(raw) };
    #[cfg(skyforge_bitcode)]
    let _submission = bitcode::begin(tcx);
    Box::new(rustc_codegen_ssa::base::codegen_crate(Batch(backend), tcx))
}

pub(super) fn handles(item: &dyn Any) -> bool {
    item.is::<OngoingCodegen<Batch>>()
}

// Both names must be vacant. Never overwrite an abandoned object, which
// could still have links from a different incremental session.
fn copy(src: &Path, dst: &Path) -> io::Result<()> {
    // A lost slot reservation also reaches this path. An NTFS hardlink
    // inherits read-only attributes. rustc needs to remove its temporary
    // objects and eventually collect every published checkpoint.
    if src.metadata()?.permissions().readonly() {
        return copy_private(src, dst);
    }
    copy_writable(src, dst)
}

fn copy_writable(src: &Path, dst: &Path) -> io::Result<()> {
    if phases::timed("object_link", || fs::hard_link(src, dst)).is_ok() {
        phases::object(phases::Object::Link);
        return Ok(());
    }
    copy_private(src, dst)
}

fn copy_private(src: &Path, dst: &Path) -> io::Result<()> {
    let mut input = fs::File::open(src)?;
    let mut output = fs::File::create_new(dst)?;
    let size = input.metadata()?.len();
    if io::copy(&mut input, &mut output)? != size {
        return Err(io::Error::other("incomplete object copy"));
    }
    phases::object(phases::Object::Copy(size));
    Ok(())
}

// The original was already hashed through this exact guarded file.
// Preserve its mtime for incremental LINK. The private file lasts only
// until rustc cleans up after linking. Never tag an incremental object
// or any of its hard links as temporary.
fn scratch_input(guard: &mut stage::Native, dst: &Path) -> io::Result<()> {
    use std::{io::Seek, os::windows::fs::OpenOptionsExt};
    const FILE_ATTRIBUTE_TEMPORARY: u32 = 0x100;
    const FILE_SHARE_READ: u32 = 1;
    let source = &guard.meta;
    let input = &mut guard.file;
    let modified = source.modified()?;
    input.rewind()?;
    let mut output = fs::File::options()
        .write(true)
        .create_new(true)
        .share_mode(FILE_SHARE_READ)
        .attributes(FILE_ATTRIBUTE_TEMPORARY)
        .open(dst)?;
    if io::copy(input, &mut output)? != source.len() {
        return Err(io::Error::other("incomplete temporary linker input"));
    }
    phases::object(phases::Object::Copy(source.len()));
    output.set_modified(modified)
}

pub(super) fn join(
    item: Box<dyn Any>,
    sess: &Session,
    incr: Option<&IncrCompSession>,
    out: &OutputFilenames,
    info: &CrateInfo,
    inputs: &mut stage::DigestInputs,
    kept: &mut stage::kept::Inputs,
) -> (CompiledModules, WorkProductMap) {
    let (mut modules, mut products) = item
        .downcast::<OngoingCodegen<Batch>>()
        .unwrap()
        .join(sess, incr, info);
    #[cfg(skyforge_bitcode)]
    bitcode::finish(incr);
    let finished = COPY.lock().unwrap().take();
    if let Some(plan) = finished {
        let plan = Arc::try_unwrap(plan).ok().expect("still running copy jobs");
        let start = if plan.after {
            Instant::now()
        } else {
            plan.started
        };
        if plan.after {
            plan.run();
        }
        if let Some(e) = plan.error.into_inner() {
            sess.dcx().fatal(format!("cannot stage reused object: {e}"));
        }
        let count = plan.jobs.len();
        assert_eq!(plan.done.into_inner(), count);
        // A working directory without its second copy of these objects
        // must never become a published session.
        if plan.store.is_none() {
            assert!(
                incr.is_some_and(|s| rustc_interface::stage::transient(&s.new_session_directory))
            );
        }
        // Reconstruct the same index and deterministic module order as
        // rustc_codegen_ssa after all copies and LLVM jobs have succeeded.
        inputs.fresh = plan.fresh;
        inputs.refreshed = plan.refreshed;
        let borrowed = plan.pool.as_ref().is_some_and(|pool| pool.borrowed());
        kept.pool = plan.pool;
        let mut created = 0usize;
        let mut compared = 0usize;
        let mut direct = plan.direct.map(Vec::into_iter);
        for wp in plan.jobs {
            let dest = if let Some(slots) = &mut direct {
                let alias = slots
                    .next()
                    .unwrap()
                    .into_inner()
                    .expect("unfinished object copy");
                match alias {
                    Prepared::Journal(path) => Some(path),
                    Prepared::Slot(source) => {
                        assert!(inputs.slots.insert(wp.cgu_name.clone(), source).is_none());
                        None
                    }
                    Prepared::Temporary(path) => {
                        assert!(inputs
                            .copied
                            .insert(wp.cgu_name.clone(), path.clone())
                            .is_none());
                        Some(path)
                    }
                    Prepared::Kept(pin) => {
                        created += usize::from(pin.new);
                        compared += usize::from(pin.compared);
                        assert!(kept.modules.insert(wp.cgu_name.clone(), pin).is_none());
                        inputs.retained += 1;
                        None
                    }
                }
            } else {
                Some(out.temp_path_for_cgu(OutputType::Object, &wp.cgu_name))
            };
            modules.modules.push(CompiledModule {
                name: wp.cgu_name.clone(),
                kind: ModuleKind::Regular,
                object: dest,
                global_asm_object: None,
                dwarf_object: None,
                bytecode: None,
                assembly: None,
                llvm_ir: None,
            });
            assert!(products
                .insert(WorkProductId::from_cgu_name(&wp.cgu_name), wp)
                .is_none());
        }
        modules.modules.sort_by(|a, b| a.name.cmp(&b.name));
        if env::var_os("SKYFORGE_TRACE").is_some()
            || env::var_os("SKYFORGE_SESSION_TRACE").is_some()
        {
            if borrowed {
                eprintln!(
                    "skyforge: measurements borrowed_objects={}",
                    kept.modules.len()
                );
            }
            if !plan.slots
                && matches!(
                    env::var("SKYFORGE_BATCH_CGU").as_deref(),
                    Ok("retain" | "slots")
                )
            {
                eprintln!(
                    "skyforge: measurements retained_objects={} new_aliases={created} equal_aliases={compared}",
                    inputs.retained
                );
            }
            if plan.scratch {
                eprintln!("skyforge: measurements scratch_objects={count}");
            }
            eprintln!(
                "skyforge: measurements batched_cgus={count} batch_cgu_us={}",
                start.elapsed().as_micros()
            );
        }
    }
    audit::finish(&modules);
    (modules, products)
}

// The scheduling types name their backend. Carry LLVM's actual shared
// bitcode and module indexes through the adapter without cloning bytes.
// The driver sees the same module name, cost, inputs and LLVM data.
type LlvmBuffer = <Llvm as WriteBackendMethods>::ModuleBuffer;
enum Buffer {
    Module(LlvmBuffer),
    View(ThinModule<Llvm>),
}
impl ModuleBufferMethods for Buffer {
    fn data(&self) -> &[u8] {
        match self {
            Self::Module(m) => m.data(),
            Self::View(t) => t.data(),
        }
    }
}

impl ExtraBackendMethods for Batch {
    type Module = <Llvm as ExtraBackendMethods>::Module;
    fn codegen_allocator<'tcx>(
        &self,
        tcx: TyCtxt<'tcx>,
        name: &str,
        methods: &[AllocatorMethod],
    ) -> Self::Module {
        self.0.codegen_allocator(tcx, name, methods)
    }
    fn compile_codegen_unit(
        &self,
        tcx: TyCtxt<'_>,
        name: Symbol,
        bitcode: bool,
    ) -> (ModuleCodegen<Self::Module>, u64) {
        let result = self.0.compile_codegen_unit(tcx, name, bitcode);
        if audit::enabled() {
            audit::inspect(tcx, name);
        }
        result
    }
}

impl WriteBackendMethods for Batch {
    type Module = <Llvm as WriteBackendMethods>::Module;
    type TargetMachine = <Llvm as WriteBackendMethods>::TargetMachine;
    type ModuleBuffer = Buffer;
    type ThinData = Option<Arc<Plan>>;
    fn supports_parallel(&self) -> bool {
        self.0.supports_parallel()
    }
    fn thread_profiler() -> Box<dyn Any> {
        Llvm::thread_profiler()
    }
    fn target_machine_factory(
        &self,
        sess: &Session,
        opt: config::OptLevel,
    ) -> TargetMachineFactoryFn<Self> {
        self.0.target_machine_factory(sess, opt)
    }
    fn optimize_and_codegen_fat_lto(
        sess: &Session,
        c: &CodegenContext,
        e: &SharedEmitter,
        f: TargetMachineFactoryFn<Self>,
        symbols: &[String],
        libs: &[PathBuf],
        modules: Vec<FatLtoInput<Self>>,
    ) -> CompiledModule {
        let modules = modules
            .into_iter()
            .map(|m| match m {
                FatLtoInput::InMemory(m) => FatLtoInput::InMemory(m),
                FatLtoInput::Serialized { name, bitcode_path } => {
                    FatLtoInput::Serialized { name, bitcode_path }
                }
            })
            .collect();
        Llvm::optimize_and_codegen_fat_lto(sess, c, e, f, symbols, libs, modules)
    }
    fn run_thin_lto(
        c: &CodegenContext,
        prof: &SelfProfilerRef,
        dcx: DiagCtxtHandle<'_>,
        symbols: &[String],
        libs: &[PathBuf],
        modules: Vec<ThinLtoInput<Self>>,
    ) -> (Vec<ThinModule<Self>>, Vec<WorkProduct>) {
        #[cfg(skyforge_bitcode)]
        let selection = bitcode::Selection::start(c);
        let inputs = modules
            .into_iter()
            .map(|t| match t {
                ThinLtoInput::Green { wp, bitcode_path } => {
                    #[cfg(skyforge_bitcode)]
                    let bitcode_path = selection.input(&wp, bitcode_path);
                    ThinLtoInput::Green { wp, bitcode_path }
                }
                ThinLtoInput::Red { name, buffer } => ThinLtoInput::Red {
                    name,
                    buffer: match buffer {
                        SerializedModule::Local(Buffer::Module(m)) => SerializedModule::Local(m),
                        SerializedModule::Local(Buffer::View(_)) => unreachable!(),
                        SerializedModule::FromRlib(v) => SerializedModule::FromRlib(v),
                        SerializedModule::FromUncompressedFile(m) => {
                            SerializedModule::FromUncompressedFile(m)
                        }
                    },
                },
            })
            .collect();
        let timer = phases::task();
        let (todo, mut copies) = Llvm::run_thin_lto(c, prof, dcx, symbols, libs, inputs);
        phases::finish(timer, "select", todo.len() + copies.len());
        audit::selected(c, &todo, copies.len());
        // Observe the real LLVM decision before any changes to scheduling.
        // The files leave the working directory only if rustc publishes it.
        if feedback() {
            use std::io::Write;
            if let (Some(dir), Ok(opt), Ok(copy)) = (
                &c.new_incr_comp_session_dir,
                u32::try_from(todo.len()),
                u32::try_from(copies.len()),
            ) {
                let mut counts = [0; 8];
                counts[..4].copy_from_slice(&opt.to_le_bytes());
                counts[4..].copy_from_slice(&copy.to_le_bytes());
                let _ = fs::File::create_new(dir.join("skyforge-lto-v1.bin"))
                    .and_then(|mut file| file.write_all(&counts));
                if env::var_os("SKYFORGE_TRACE").is_some()
                    || env::var_os("SKYFORGE_SESSION_TRACE").is_some()
                {
                    eprintln!("skyforge: measurements lto_optimize={opt} lto_copy={copy}");
                }
            }
        }
        // Only the single native-object shape has an exact reconstruction.
        // Hand uncommon cases (asm, split DWARF, extra outputs) back unchanged.
        let cfg = &c.module_config;
        let mut plan = None;
        if batching()
            && copies.len() >= CHUNK
            && c.old_incr_comp_session_dir.is_some()
            && c.new_incr_comp_session_dir.is_some()
            && !cfg.emit_ir
            && !cfg.emit_asm
            && !cfg.emit_bc
            && cfg.emit_obj != EmitObj::None
            && copies.iter().all(|wp| {
                let n = &wp.cgu_name;
                !n.is_empty()
                    && n.bytes()
                        .all(|b| b.is_ascii_alphanumeric() || b == b'_' || b == b'-' || b == b'.')
                    && wp.saved_files.len() == 1
                    && wp
                        .saved_files
                        .get("o")
                        .is_some_and(|s| *s == format!("{n}.o"))
            })
        {
            let digest = stage::digest_reserved();
            let stage = env::var("SKYFORGE_OBJECT_STAGE");
            let direct = digest && stage.as_deref() == Ok("digest");
            let journal = digest && stage.as_deref() == Ok("journal");
            let mode = env::var("SKYFORGE_BATCH_CGU");
            let slots = journal && mode.as_deref() == Ok("slots");
            let pool = if !digest && mode.as_deref() == Ok("borrow") && copies.len() <= 512 {
                stage::kept::Pool::borrow(
                    c.old_incr_comp_session_dir.as_deref().unwrap(),
                    &c.output_filenames
                        .temp_path_for_cgu(OutputType::Object, "probe"),
                    crate::views::local_ntfs,
                )
            } else if slots || (direct || journal) && mode.as_deref() == Ok("retain") {
                stage::kept::Pool::open(crate::views::local_ntfs, slots, direct)
            } else {
                None
            };
            let slots = slots && pool.is_some();
            let (refreshed, bound) = if journal && !slots {
                stage::journal_inputs(
                    &c.output_filenames,
                    copies.iter().map(|wp| wp.cgu_name.as_str()),
                    pool.is_some(),
                    c.old_incr_comp_session_dir.as_deref().unwrap(),
                    copies.len() + todo.len(),
                )
            } else {
                Default::default()
            };
            let p = Arc::new(Plan {
                slots,
                refreshed,
                bound,
                journal,
                direct: (pool.is_some()
                    || direct && matches!(mode.as_deref(), Ok("fused" | "scratch" | "retain")))
                .then(|| (0..copies.len()).map(|_| OnceLock::new()).collect()),
                pool,
                scratch: direct && mode.as_deref() == Ok("scratch"),
                fresh: if digest {
                    todo.iter().map(|m| m.name().to_owned()).collect()
                } else {
                    Default::default()
                },
                old: c.old_incr_comp_session_dir.clone().unwrap(),
                store: c
                    .new_incr_comp_session_dir
                    .clone()
                    .filter(|dir| !rustc_interface::stage::transient(dir)),
                outputs: c.output_filenames.clone(),
                after: mode.as_deref() == Ok("after"),
                jobs: std::mem::take(&mut copies),
                next: AtomicUsize::new(0),
                done: AtomicUsize::new(0),
                started: Instant::now(),
                error: OnceLock::new(),
            });
            assert!(COPY.lock().unwrap().replace(p.clone()).is_none());
            if !p.after {
                if todo.is_empty() {
                    p.run();
                }
                plan = Some(p);
            }
        }
        let todo = todo
            .into_iter()
            .map(|module| {
                let name = CString::new(module.name()).unwrap();
                ThinModule {
                    idx: 0,
                    shared: Arc::new(ThinShared {
                        data: plan.clone(),
                        module_names: vec![name],
                        modules: vec![SerializedModule::Local(Buffer::View(module))],
                    }),
                }
            })
            .collect();
        (todo, copies)
    }
    fn optimize(
        c: &CodegenContext,
        p: &SelfProfilerRef,
        e: &SharedEmitter,
        m: &mut ModuleCodegen<Self::Module>,
        cfg: &ModuleConfig,
    ) {
        Llvm::optimize(c, p, e, m, cfg)
    }
    fn optimize_and_codegen_thin(
        c: &CodegenContext,
        p: &SelfProfilerRef,
        e: &SharedEmitter,
        f: TargetMachineFactoryFn<Self>,
        thin: ThinModule<Self>,
    ) -> CompiledModule {
        let SerializedModule::Local(Buffer::View(original)) = &thin.shared.modules[thin.idx] else {
            unreachable!()
        };
        let module = ThinModule {
            shared: original.shared.clone(),
            idx: original.idx,
        };
        let timer = phases::task();
        let done = Llvm::optimize_and_codegen_thin(c, p, e, f, module);
        phases::finish(timer, "optimize", 1);
        if let Some(plan) = &thin.shared.data {
            plan.run();
        }
        done
    }
    fn codegen(
        c: &CodegenContext,
        p: &SelfProfilerRef,
        e: &SharedEmitter,
        m: ModuleCodegen<Self::Module>,
        cfg: &ModuleConfig,
    ) -> CompiledModule {
        Llvm::codegen(c, p, e, m, cfg)
    }
    fn serialize_module(m: Self::Module, thin: bool) -> Self::ModuleBuffer {
        Buffer::Module(Llvm::serialize_module(m, thin))
    }
}
