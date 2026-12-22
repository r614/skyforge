//! Recover the result of an already-green boolean query on the pinned rustc.
//! The dep graph contains its typed result fingerprint even when the query
//! does not store a separate on-disk value. No TyCtxt data survives a job.
use rustc_data_structures::fingerprint::Fingerprint;
use rustc_middle::{
    dep_graph::{hash_result, DepKind, DepNode, DepNodeKey, SerializedDepNodeIndex, TaskDepsRef},
    queries,
    query::{QueryCache, QueryVTable},
    ty::{self, Ty, TyCtxt},
};
use rustc_span::def_id::DefId;
use std::{
    env,
    sync::{
        atomic::{AtomicBool, AtomicUsize, Ordering::Relaxed},
        OnceLock,
    },
};

type Input<'tcx> = ty::PseudoCanonicalInput<'tcx, Ty<'tcx>>;
type Predicate = for<'tcx> fn(TyCtxt<'tcx>, Input<'tcx>) -> bool;
type Clauses = for<'tcx> fn(TyCtxt<'tcx>, (DefId, ty::GenericArgsRef<'tcx>)) -> bool;

// Common trait selection and drop glue. The latter reads tcx.limits(())
// for its recursion budget. rustc must validate that edge, along with
// destructor selection and all component types, before we can recover it.
const PREDICATES: usize = 5;
const NAMES: [&str; PREDICATES + 1] = [
    "is_copy_raw",
    "is_sized_raw",
    "is_freeze_raw",
    "is_unpin_raw",
    "needs_drop_raw",
    "instantiate_and_check_impossible_clauses",
];
struct Hooks {
    original: [Predicate; PREDICATES],
    clauses: Clauses,
    audit: bool,
    trace: bool,
}
static HOOKS: OnceLock<Hooks> = OnceLock::new();
static HASHES: OnceLock<[Fingerprint; 2]> = OnceLock::new();
static REPORT: AtomicBool = AtomicBool::new(false);
static RUNS: [AtomicUsize; NAMES.len()] = [const { AtomicUsize::new(0) }; NAMES.len()];
static MATCHES: [AtomicUsize; NAMES.len()] = [const { AtomicUsize::new(0) }; NAMES.len()];
static IMPOSSIBLE: AtomicUsize = AtomicUsize::new(0);

pub fn install(providers: &mut queries::Providers) {
    let audit = match env::var("SKYFORGE_GREEN").as_deref() {
        Ok("1") => false,
        Ok("audit") => true,
        _ => return,
    };
    let trace = env::var_os("SKYFORGE_TRACE").is_some();
    let original: [Predicate; PREDICATES] = [
        providers.is_copy_raw,
        providers.is_sized_raw,
        providers.is_freeze_raw,
        providers.is_unpin_raw,
        providers.needs_drop_raw,
    ];
    let clauses: Clauses = providers.instantiate_and_check_impossible_clauses;
    // A worker serves serial jobs with the same backend. Decline a change
    // of provider table or mode rather than call the wrong original.
    let hooks = HOOKS.get_or_init(|| Hooks {
        original,
        clauses,
        audit,
        trace,
    });
    if hooks.audit != audit
        || hooks.trace != trace
        || !std::ptr::fn_addr_eq(hooks.clauses, clauses)
        || !hooks
            .original
            .iter()
            .zip(original)
            .all(|(&a, b)| std::ptr::fn_addr_eq(a, b))
    {
        return;
    }
    if trace {
        for counter in RUNS.iter().chain(&MATCHES) {
            counter.store(0, Relaxed);
        }
        IMPOSSIBLE.store(0, Relaxed);
        REPORT.store(true, Relaxed);
    }
    macro_rules! wrap {
        ($name:ident, $index:expr) => {
            wrap!($name, $index, original[$index]);
        };
        ($name:ident, $index:expr, $($original:tt)+) => {
            providers.$name = |tcx, key| {
                let query = &tcx.query_system.query_vtables.$name;
                let answer = if eligible(query) {
                    recovered(tcx, query.dep_kind, &key)
                } else {
                    None
                };
                resolve($index, answer, |h| (h.$($original)+)(tcx, key))
            };
        };
    }
    wrap!(is_copy_raw, 0);
    wrap!(is_sized_raw, 1);
    wrap!(is_freeze_raw, 2);
    wrap!(is_unpin_raw, 3);
    wrap!(needs_drop_raw, 4);
    // The collector and vtable builder must agree on which methods can
    // exist. The key includes both method and concrete arguments.
    wrap!(
        instantiate_and_check_impossible_clauses,
        PREDICATES,
        clauses
    );
}

pub(super) fn eligible<C: QueryCache>(query: &QueryVTable<'_, C>) -> bool {
    query.hash_value_fn.is_some()
        && !query.eval_always
        && !query.feedable
        && !query.cache_on_disk_local
        && !query.separate_provide_extern
}

pub(super) fn previous<'tcx>(
    tcx: TyCtxt<'tcx>,
    kind: DepKind,
    key: &impl DepNodeKey<'tcx>,
) -> Option<(SerializedDepNodeIndex, Fingerprint)> {
    // rustc_query_impl::execution::load_from_disk_or_invoke_provider_green
    // calls the provider under with_ignore *after* checking dependencies
    // and promoting diagnostics. A normal computation records reads under
    // TaskDepsRef::Allow and must always run, even if its result is equal.
    if !ty::tls::with_context_opt(|cx| {
        cx.is_some_and(|cx| cx.query.is_some() && matches!(cx.task_deps, TaskDepsRef::Ignore))
    }) {
        return None;
    }
    let graph = tcx.dep_graph.data()?;
    let flags = &tcx.sess.opts.unstable_opts;
    if flags.incremental_verify_ich || flags.query_dep_graph || flags.codegen_backend.is_some() {
        return None;
    }
    let node = DepNode::construct(tcx, kind, key);
    // Never ask the graph to force an unknown node from inside its own
    // provider. On the green branch this returns the existing indices.
    if !tcx.dep_graph.is_green(&node) {
        return None;
    }
    let (index, _) = graph.try_mark_green(tcx, &node)?;
    Some((index, graph.prev_value_fingerprint_of(index)))
}

fn recovered<'tcx>(tcx: TyCtxt<'tcx>, kind: DepKind, key: &impl DepNodeKey<'tcx>) -> Option<bool> {
    let (_, prior) = previous(tcx, kind, key)?;
    // This is the exact typed hash used by rustc_query_impl::query_vtables.
    // Exhaust the two possible values and require a unique match.
    let hashes = HASHES.get_or_init(|| {
        tcx.with_stable_hashing_context(|mut hcx| {
            [hash_result(&mut hcx, &false), hash_result(&mut hcx, &true)]
        })
    });
    match (prior == hashes[0], prior == hashes[1]) {
        (true, false) => Some(false),
        (false, true) => Some(true),
        _ => None,
    }
}

fn resolve(i: usize, answer: Option<bool>, original: impl FnOnce(&Hooks) -> bool) -> bool {
    let hooks = HOOKS.get().unwrap();
    if let Some(expected) = answer {
        if hooks.trace {
            MATCHES[i].fetch_add(1, Relaxed);
            if i == PREDICATES && expected {
                IMPOSSIBLE.fetch_add(1, Relaxed);
            }
        }
        if !hooks.audit {
            return expected;
        }
    }
    if hooks.trace {
        RUNS[i].fetch_add(1, Relaxed);
    }
    let result = original(hooks);
    if let Some(expected) = answer {
        assert_eq!(result, expected, "green {} disagrees with rustc", NAMES[i]);
    }
    result
}

pub fn report() {
    if !REPORT.swap(false, Relaxed) {
        return;
    }
    let audit = HOOKS.get().unwrap().audit;
    eprintln!("skyforge: green impossible={}", IMPOSSIBLE.load(Relaxed));
    for (i, name) in NAMES.iter().enumerate() {
        let runs = RUNS[i].load(Relaxed);
        let hits = MATCHES[i].load(Relaxed);
        let (reused, audited) = if audit { (0, hits) } else { (hits, 0) };
        eprintln!("skyforge: green query={name} runs={runs} reused={reused} audited={audited}");
    }
}
