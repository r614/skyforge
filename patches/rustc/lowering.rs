//! Request independent HIR owners on the compiler's existing thread pool.
//! Use the normal query provider for every owner. The subsequent crate walk
//! and analysis still have to run. Never skip lowering on account of a hash.
use rustc_data_structures::sync::{is_dyn_thread_safe, par_for_each_in};
use rustc_middle::{middle::resolve::AstOwner, ty::TyCtxt};
use rustc_session::config::OutputType;
use std::{env, time::Instant};

/// Sample the completed analysis before code generation. Do not force a
/// lowering query or consume an AST entry. Run only in diagnostic builds.
pub(super) fn report(tcx: TyCtxt<'_>) {
    if env::var_os("SKYFORGE_TRACE").is_none() {
        return;
    }
    let nodes = tcx.index_ast(());
    let mut holes = 0;
    let mut owners = 0;
    let mut resolutions = 0;
    let mut scopes = 0;
    for cell in nodes.iter() {
        if cell.is_stolen() {
            continue;
        }
        let entry = cell.borrow();
        if matches!(entry.1, AstOwner::NonOwner) {
            holes += 1;
        } else {
            owners += 1;
        }
        resolutions = resolutions.max(entry.0.partial_res_map.len());
        scopes = scopes.max(entry.0.owners.len());
    }
    eprintln!(
        "skyforge: measurements ast_slots={} ast_holes={holes} ast_owners={owners} partial_resolutions={resolutions} resolver_owners={scopes}",
        nodes.len()
    );
}

pub(super) fn prefetch(tcx: TyCtxt<'_>) {
    let opts = &tcx.sess.opts;
    if !opts.test
        || opts.incremental.is_none()
        || opts.unstable_opts.no_analysis
        || !opts.output_types.contains_key(&OutputType::Exe)
        || !opts
            .output_types
            .iter()
            .all(|(k, p)| matches!(k, OutputType::Exe | OutputType::DepInfo) && p.is_none())
        || env::var("SKYFORGE_PREFETCH_HIR").as_deref() != Ok("1")
        || !is_dyn_thread_safe()
        || tcx.dcx().has_errors().is_some()
    {
        return;
    }

    let start = Instant::now();
    tcx.ensure_done().resolve_type_relative_delegations(());
    let index = tcx.index_ast(());
    if tcx.dcx().has_errors().is_some() {
        return;
    }
    // This is a driver callback after expansion, outside the query graph.
    // No lowering job has been scheduled by this driver. Take a snapshot
    // of the IDs first. No borrow can survive the start of parallel work.
    // A slot already consumed by rustc needs no scheduling hint.
    let owners: Vec<_> = index
        .iter_enumerated()
        .filter_map(|(id, node)| {
            if node.is_stolen() || matches!(&node.borrow().1, AstOwner::NonOwner) {
                None
            } else {
                Some(id)
            }
        })
        .collect();
    let count = owners.len();
    let indexed = start.elapsed();
    par_for_each_in(owners, |id| {
        tcx.ensure_done().lower_to_hir(*id);
    });
    if env::var_os("SKYFORGE_TRACE").is_some() || env::var_os("SKYFORGE_SESSION_TRACE").is_some() {
        eprintln!(
            "skyforge: measurements hir_prefetched={count} index_us={} prefetch_us={}",
            indexed.as_micros(),
            start.elapsed().as_micros()
        );
    }
}
