//! Trace provider executions without retaining query keys or changing answers.
use rustc_middle::{queries, ty::TyCtxt};
use std::sync::{
    atomic::{AtomicUsize, Ordering::Relaxed},
    OnceLock,
};

// The driver processes exactly one rustc invocation per OS process.
static ORIGINAL: OnceLock<queries::Providers> = OnceLock::new();
static TYPECK: AtomicUsize = AtomicUsize::new(0);
static BORROWCK: AtomicUsize = AtomicUsize::new(0);
static MIR: AtomicUsize = AtomicUsize::new(0);

pub fn install(providers: &mut queries::Providers) {
    if ORIGINAL.set(*providers).is_err() {
        return;
    }
    providers.typeck_root = |tcx, key| {
        TYPECK.fetch_add(1, Relaxed);
        (ORIGINAL.get().unwrap().typeck_root)(tcx, key)
    };
    providers.mir_borrowck = |tcx, key| {
        BORROWCK.fetch_add(1, Relaxed);
        (ORIGINAL.get().unwrap().mir_borrowck)(tcx, key)
    };
    providers.optimized_mir = |tcx, key| {
        MIR.fetch_add(1, Relaxed);
        (ORIGINAL.get().unwrap().optimized_mir)(tcx, key)
    };
}

pub fn report(tcx: TyCtxt<'_>) {
    let tables = &tcx.query_system.query_vtables;
    eprintln!(
        "skyforge: queries typeck_entries={} typeck_runs={} borrowck_runs={} local_mir_runs={}",
        tables.typeck_root.cache.len(),
        TYPECK.load(Relaxed),
        BORROWCK.load(Relaxed),
        MIR.load(Relaxed)
    );
}
