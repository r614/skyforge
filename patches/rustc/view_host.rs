//! Staged compiler for one immutable adapter. Never run against project inputs.
#![feature(rustc_private)]
#![forbid(unsafe_code)]

extern crate rustc_driver;
extern crate rustc_hir;
extern crate rustc_interface;
extern crate rustc_middle;
extern crate rustc_session;
extern crate rustc_span;
extern crate rustc_structures;
extern crate rustc_target;

use rustc_driver::{Callbacks, Compilation};
use rustc_hir::def::{CtorKind, CtorOf, DefKind};
use rustc_interface::interface::{Compiler, Config};
use rustc_middle::{
    mir::{
        AggregateKind, Body, Local, MirSource, Operand, Place, Rvalue, START_BLOCK, TerminatorKind,
    },
    ty::TyCtxt,
};
use rustc_session::{
    EarlyDiagCtxt,
    config::{Input, OutFileName},
};
use rustc_span::{def_id::LocalDefId, edition::Edition};
use rustc_structures::CrateType;
use rustc_target::spec::TargetTuple;
use std::{env, fs, process::ExitCode, sync::OnceLock};

static PATCHED: OnceLock<LocalDefId> = OnceLock::new();
type Provider = for<'tcx> fn(TyCtxt<'tcx>, LocalDefId) -> &'tcx Body<'tcx>;
static ORIGINAL: OnceLock<Provider> = OnceLock::new();

fn adapter<'tcx>(tcx: TyCtxt<'tcx>, id: LocalDefId) -> &'tcx Body<'tcx> {
    let did = id.to_def_id();
    if tcx.def_kind(did) != DefKind::Fn || tcx.def_path_str(did) != "into_mmap" {
        return ORIGINAL.get().unwrap()(tcx, id);
    }
    let bad = || -> ! { tcx.dcx().fatal("unexpected query-view constructor") };
    let sig = tcx
        .fn_sig(did)
        .instantiate_identity()
        .skip_norm_wip()
        .skip_binder();
    if tcx.generics_of(did).count() != 0 || sig.inputs().len() != 1 {
        bad();
    }
    let inner = sig.inputs()[0].ty_adt_def().unwrap_or_else(|| bad());
    let outer = sig.output().ty_adt_def().unwrap_or_else(|| bad());
    if tcx.def_path_str(inner.did()) != "memmap2::Mmap"
        || tcx.def_path_str(outer.did()) != "rustc_data_structures::memmap::Mmap"
        || !outer.is_struct()
    {
        bad();
    }
    let variant = outer.non_enum_variant();
    let ctor = variant.ctor_def_id().unwrap_or_else(|| bad());
    if variant.fields.len() != 1
        || tcx
            .type_of(variant.fields.raw[0].did)
            .instantiate_identity()
            .skip_norm_wip()
            != sig.inputs()[0]
        || tcx.def_kind(ctor) != DefKind::Ctor(CtorOf::Struct, CtorKind::Fn)
        || tcx
            .fn_sig(ctor)
            .instantiate_identity()
            .skip_norm_wip()
            .skip_binder()
            != sig
    {
        bad();
    }

    // rustc_mir_transform::optimized_mir returns this same body for constructors.
    let original = tcx.mir_for_ctfe(ctor);
    let block = &original.basic_blocks[START_BLOCK];
    if original.arg_count != 1
        || original.local_decls.len() != 2
        || original.local_decls[Local::arg(0)].ty != sig.inputs()[0]
        || original.return_ty() != sig.output()
        || original.basic_blocks.len() != 1
        || block.statements.len() != 1
        || !matches!(block.terminator().kind, TerminatorKind::Return)
    {
        bad();
    }
    let Some((ret, Rvalue::Aggregate(kind, fields))) = block.statements[0].kind.as_assign() else {
        bad()
    };
    if *ret != Place::return_place()
        || !matches!(&**kind, AggregateKind::Adt(def, _, args, None, None)
            if *def == outer.did() && args.is_empty())
        || !matches!(fields.raw.as_slice(), [Operand::Move(place)] if *place == Place::from(Local::arg(0)))
        || PATCHED.set(id).is_err()
    {
        bad();
    }
    let mut body = original.clone();
    body.source = MirSource::item(did);
    tcx.arena.alloc(body)
}

struct Host;
impl Callbacks for Host {
    fn config(&mut self, config: &mut Config) {
        let exe = env::current_exe().unwrap();
        let stage = exe.parent().unwrap();
        let source = stage.join("view_adapter.rs");
        if rustc_interface::util::rustc_version_str() != Some("1.100.1 (20ddd0171 2026-11-25)")
            || config.opts.target_triple != TargetTuple::from_tuple("x86_64-pc-windows-msvc")
            || config.opts.crate_name.as_deref() != Some("sf_view_adapter")
            || config.opts.crate_types != [CrateType::Rlib]
            || config.opts.edition != Edition::Edition2024
            || !config.opts.cg.prefer_dynamic
            || config.opts.incremental.is_some()
            || config.override_queries.is_some()
            || !config.crate_cfg.iter().any(|s| s == "skyforge_query_view")
            || !matches!(&config.input, Input::File(path) if path == &source)
            || fs::read(&source).ok().as_deref() != Some(include_bytes!("view_adapter.rs"))
            || config.output_file != Some(OutFileName::Real(stage.join("libsf_view_adapter.rlib")))
        {
            EarlyDiagCtxt::new(config.opts.error_format)
                .early_fatal("query-view host only builds the staged adapter");
        }
        // Read no further source from the staged path after validating it.
        // The function receiving constructor MIR is exactly the one embedded
        // when this build-only host was compiled.
        config.input = Input::Str {
            name: rustc_span::FileName::Custom("view_adapter.rs".into()),
            input: include_str!("view_adapter.rs").into(),
        };
        config.override_queries = Some(|_, providers| {
            ORIGINAL.set(providers.queries.optimized_mir).unwrap();
            providers.queries.optimized_mir = adapter;
        });
    }

    fn after_analysis<'tcx>(&mut self, _: &Compiler, tcx: TyCtxt<'tcx>) -> Compilation {
        let parts = tcx.collect_and_partition_mono_items(());
        if !PATCHED
            .get()
            .is_some_and(|id| parts.all_mono_items.contains(&id.to_def_id()))
        {
            tcx.dcx().fatal("missing staged query-view constructor");
        }
        Compilation::Continue
    }
}

fn main() -> ExitCode {
    let args: Vec<_> = env::args().collect();
    let code = rustc_driver::catch_with_exit_code(|| rustc_driver::run_compiler(&args, &mut Host));
    if PATCHED.get().is_none() {
        return ExitCode::FAILURE;
    }
    code
}
