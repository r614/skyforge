//! Build-time driver for the isolated Skyforge experiment. Only the temporary
//! compiler build uses these callbacks. Neither the installed compiler nor
//! the compiler handling project inputs gets a query override.
#![feature(rustc_private)]
#![forbid(unsafe_code)]

extern crate rustc_driver;
extern crate rustc_hir;
extern crate rustc_interface;
extern crate rustc_middle;
extern crate rustc_session;
extern crate rustc_span;
extern crate rustc_target;

use rustc_driver::{Callbacks, Compilation};
use rustc_hir::def::DefKind;
use rustc_interface::interface::{Compiler, Config};
use rustc_middle::{
    mir::{Body, Operand, TerminatorKind},
    mono::MonoItem,
    ty::TyCtxt,
};
use rustc_session::{
    config::{Input, OutFileName},
    EarlyDiagCtxt,
};
use rustc_span::def_id::DefId;
use rustc_target::spec::TargetTuple;
use std::{env, process::ExitCode, sync::OnceLock};

const SUBMIT: &str = "rustc_codegen_ssa::back::write::submit_pre_lto_module_to_llvm";
const HOOK: &str = "batch::skyforge_bitcode_copy";

type Provider = for<'tcx> fn(TyCtxt<'tcx>, DefId) -> &'tcx Body<'tcx>;
static ORIGINAL: OnceLock<Provider> = OnceLock::new();
static PATCHED: OnceLock<(DefId, DefId)> = OnceLock::new();

fn optimized_mir<'tcx>(tcx: TyCtxt<'tcx>, id: DefId) -> &'tcx Body<'tcx> {
    let original = ORIGINAL.get().unwrap()(tcx, id);
    if tcx.crate_name(id.krate).as_str() != "rustc_codegen_ssa" || tcx.def_path_str(id) != SUBMIT {
        return original;
    }
    if original.arg_count != 3
        || original.basic_blocks.len() != 31
        || tcx.generics_of(id).count() != 1
    {
        tcx.dcx()
            .fatal("unexpected pre-LTO submitter in rustc_codegen_ssa");
    }
    let hook = tcx
        .hir_crate_items(())
        .free_items()
        .map(|item| item.owner_id.to_def_id())
        .find(|&item| tcx.def_path_str(item) == HOOK)
        .unwrap_or_else(|| tcx.dcx().fatal("missing Skyforge bitcode hook"));
    if tcx.def_kind(hook) != DefKind::Fn || tcx.generics_of(hook).count() != 0 {
        tcx.dcx().fatal("expected a non-generic bitcode hook");
    }

    // Change only the function operand. Preserve the arguments, return place,
    // error handling, unwind edges and the send to the codegen coordinator.
    let mut body = original.clone();
    let mut changed = 0;
    for block in body.basic_blocks.as_mut_preserves_cfg().iter_mut() {
        let term = block.terminator_mut();
        let TerminatorKind::Call { func, args, .. } = &mut term.kind else {
            continue;
        };
        let Some((callee, params)) = func.const_fn_def() else {
            continue;
        };
        // Diagnostic paths can be shortened by a local extern crate alias.
        if tcx.crate_name(callee.krate).as_str() != "rustc_fs_util"
            || !tcx.parent(callee).is_crate_root()
            || tcx.item_name(callee).as_str() != "link_or_copy"
        {
            continue;
        }
        let sig = tcx.fn_sig(callee).instantiate(tcx, params).skip_norm_wip();
        let replacement = tcx.fn_sig(hook).instantiate_identity().skip_norm_wip();
        if params.len() != 2
            || args.len() != 2
            || tcx.instantiate_bound_regions_with_erased(sig)
                != tcx.instantiate_bound_regions_with_erased(replacement)
        {
            tcx.dcx().fatal("unexpected bitcode copy signature");
        }
        *func = Operand::function_handle(tcx, hook, &[], term.source_info.span);
        changed += 1;
    }
    if changed != 1 || PATCHED.set((id, hook)).is_err() {
        tcx.dcx().fatal(format!(
            "expected one pre-LTO bitcode copy call, found {changed} in {id:?}"
        ));
    }
    tcx.arena.alloc(body)
}

struct Host;
impl Callbacks for Host {
    fn config(&mut self, config: &mut Config) {
        let exe = env::current_exe().unwrap();
        let stage = exe.parent().unwrap();
        if rustc_interface::util::rustc_version_str() != Some("1.100.1 (20ddd0171 2026-11-25)")
            || config.opts.target_triple != TargetTuple::from_tuple("x86_64-pc-windows-msvc")
            || config.opts.crate_name.as_deref() != Some("skyforge_rustc")
            || config.opts.incremental.is_some()
            || config.override_queries.is_some()
            || !config.crate_cfg.iter().any(|s| s == "skyforge_bitcode")
            || !matches!(&config.input, Input::File(path) if path == &stage.join("driver/src/main.rs"))
            || config.output_file != Some(OutFileName::Real(stage.join("skyforge-rustc.exe")))
        {
            EarlyDiagCtxt::new(config.opts.error_format)
                .early_fatal("bitcode host only builds the staged Skyforge compiler");
        }
        config.override_queries = Some(|_, providers| {
            ORIGINAL
                .set(providers.extern_queries.optimized_mir)
                .unwrap();
            providers.extern_queries.optimized_mir = optimized_mir;
        });
    }

    fn after_analysis<'tcx>(&mut self, _: &Compiler, tcx: TyCtxt<'tcx>) -> Compilation {
        // Only Batch knows how to resolve a deferred bitcode input. Reject
        // any other specialization of this function in the driver build.
        let parts = tcx.collect_and_partition_mono_items(());
        let Some(&(submit, hook)) = PATCHED.get() else {
            tcx.dcx().fatal("pre-LTO submitter was not compiled");
        };
        let mut batch = false;
        for unit in parts.codegen_units {
            for item in unit.items().keys() {
                let MonoItem::Fn(instance) = item else {
                    continue;
                };
                if instance.def_id() != submit {
                    continue;
                }
                if !instance.args.type_at(0).ty_adt_def().is_some_and(|adt| {
                    adt.did().is_local() && tcx.def_path_str(adt.did()) == "batch::Batch"
                }) {
                    tcx.dcx()
                        .fatal("unexpected pre-LTO backend in Skyforge compiler");
                }
                batch = true;
            }
        }
        if !batch || !parts.all_mono_items.contains(&hook) {
            tcx.dcx()
                .fatal("bitcode hook or Batch submitter not instantiated");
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
