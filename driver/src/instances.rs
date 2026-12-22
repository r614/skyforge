//! Extend the pinned compiler's query cache with concrete selections and
//! associated types. No other compiler reads entries for these dep kinds.
//! Require rustc's green path and its exact result fingerprint on each hit.
use super::green::{eligible, previous};
use rustc_middle::{
    dep_graph::hash_result,
    queries::{
        resolve_instance_raw as instance,
        try_normalize_generic_arg_after_erasing_regions as normalization,
    },
    query::{erase, on_disk_cache::CacheEncoder, QueryCache},
    ty::{self, codec::TyEncoder, TyCtxt, TypeVisitableExt},
    util::Providers,
};
use std::{
    env,
    sync::{
        atomic::{AtomicBool, AtomicUsize, Ordering::Relaxed},
        OnceLock,
    },
};

type Resolve = for<'tcx> fn(TyCtxt<'tcx>, instance::Key<'tcx>) -> instance::Value<'tcx>;
type Normalize = for<'tcx> fn(TyCtxt<'tcx>, normalization::Key<'tcx>) -> normalization::Value<'tcx>;
type Encode = for<'tcx> fn(TyCtxt<'tcx>, &mut CacheEncoder<'tcx>);

struct Hooks {
    resolve: Resolve,
    normalize: Normalize,
    encode: Encode,
    audit: bool,
    trace: bool,
}

struct Counts {
    runs: AtomicUsize,
    hits: AtomicUsize,
    written: AtomicUsize,
    bytes: AtomicUsize,
}

impl Counts {
    const fn new() -> Self {
        Self {
            runs: AtomicUsize::new(0),
            hits: AtomicUsize::new(0),
            written: AtomicUsize::new(0),
            bytes: AtomicUsize::new(0),
        }
    }

    fn reset(&self) {
        for counter in [&self.runs, &self.hits, &self.written, &self.bytes] {
            counter.store(0, Relaxed);
        }
    }

    fn report(&self, name: &str, audit: bool) {
        let hits = self.hits.load(Relaxed);
        let (restored, audited) = if audit { (0, hits) } else { (hits, 0) };
        eprintln!("skyforge: {name} written={} payload_bytes={} providers={} restored={restored} audited={audited}",
            self.written.load(Relaxed), self.bytes.load(Relaxed), self.runs.load(Relaxed));
    }
}
static HOOKS: OnceLock<Hooks> = OnceLock::new();
static REPORT: AtomicBool = AtomicBool::new(false);
static INSTANCES: Counts = Counts::new();
static FOREIGN: AtomicUsize = AtomicUsize::new(0);
static PROJECTIONS: Counts = Counts::new();

pub fn install(providers: &mut Providers) {
    let audit = match env::var("SKYFORGE_TYPED_QUERIES").as_deref() {
        Ok("1") => false,
        Ok("audit") => true,
        _ => return,
    };
    let trace = env::var_os("SKYFORGE_TRACE").is_some();
    let resolve = providers.queries.resolve_instance_raw;
    let normalize = providers
        .queries
        .try_normalize_generic_arg_after_erasing_regions;
    let encode = providers.hooks.encode_query_values;
    let old = HOOKS.get_or_init(|| Hooks {
        resolve,
        normalize,
        encode,
        audit,
        trace,
    });
    if !std::ptr::fn_addr_eq(old.resolve, resolve)
        || !std::ptr::fn_addr_eq(old.normalize, normalize)
        || !std::ptr::fn_addr_eq(old.encode, encode)
        || old.audit != audit
        || old.trace != trace
    {
        return;
    }
    if trace {
        INSTANCES.reset();
        FOREIGN.store(0, Relaxed);
        PROJECTIONS.reset();
        REPORT.store(true, Relaxed);
    }
    providers.hooks.encode_query_values = save;
    providers.queries.resolve_instance_raw = dispatch;
    providers
        .queries
        .try_normalize_generic_arg_after_erasing_regions = project;
}

fn concrete<'tcx>(v: impl TypeVisitableExt<TyCtxt<'tcx>>) -> bool {
    !v.has_param()
        && !v.has_infer()
        && !v.has_placeholders()
        && !v.has_escaping_bound_vars()
        && !v.has_non_region_error()
}

// Only keep an implementing method. Trivial free functions, unresolved
// instances, errors and shims use rustc as usual.
fn selected<'tcx>(
    key: instance::Key<'tcx>,
    value: instance::Value<'tcx>,
) -> Option<instance::Value<'tcx>> {
    matches!(value, Ok(Some(ty::Instance {def: ty::InstanceKind::Item(id), args}))
        if id != key.value.0 && args.len() <= 32 && concrete(args))
    .then_some(value)
}

// NoSolution is deliberately not serializable. Store just the successful
// concrete type in rustc's own format. This query has no native loader and
// is excluded entirely if the pinned compiler starts caching it itself.
fn projected<'tcx>(
    key: normalization::Key<'tcx>,
    value: normalization::Value<'tcx>,
) -> Option<ty::Ty<'tcx>> {
    let ty = value.ok()?.as_type()?;
    (key.value.as_type()?.has_aliases() && !ty.has_aliases() && concrete(ty)).then_some(ty)
}

fn save<'tcx>(tcx: TyCtxt<'tcx>, encoder: &mut CacheEncoder<'tcx>) {
    let hooks = HOOKS.get().unwrap();
    (hooks.encode)(tcx, encoder);
    // Share one small soft budget across both tables. No new map or
    // pointer survives rustc's final, quiescent serialization pass.
    let mut left = 2048usize;
    let start = encoder.position();
    macro_rules! write {
        ($kind:ident, $select:ident, $counts:ident) => {{
            let query = &tcx.query_system.query_vtables.$kind;
            if eligible(query) && query.cache.len() <= 32_768 && left > 0 {
                let before = left;
                let offset = encoder.position();
                query.cache.for_each(&mut |key, value, index| {
                    if left == 0 || encoder.position() - start >= 128 * 1024 {
                        return;
                    }
                    if let Some(result) = $select(*key, erase::restore_val(*value)) {
                        encoder.encode_query_value(index, &result);
                        left -= 1;
                    }
                });
                if hooks.trace {
                    $counts.written.store(before - left, Relaxed);
                    $counts.bytes.store(encoder.position() - offset, Relaxed);
                }
            }
        }};
    }
    write!(resolve_instance_raw, selected, INSTANCES);
    write!(
        try_normalize_generic_arg_after_erasing_regions,
        projected,
        PROJECTIONS
    );
}

fn load<'tcx>(tcx: TyCtxt<'tcx>, key: instance::Key<'tcx>) -> Option<instance::Value<'tcx>> {
    let cache = tcx.query_system.on_disk_cache.as_ref()?;
    let query = &tcx.query_system.query_vtables.resolve_instance_raw;
    if !eligible(query) {
        return None;
    }
    let (index, expected) = previous(tcx, query.dep_kind, &key)?;
    // Use the same guard as rustc_query_impl::incremental::try_load_from_disk.
    // Type interning and definition remapping belong to this invocation.
    let result = tcx
        .dep_graph
        .with_query_deserialization(|| cache.try_load_query_value(tcx, index))?;
    let result = selected(key, result)?;
    let actual = tcx.with_stable_hashing_context(|mut hcx| hash_result(&mut hcx, &result));
    (actual == expected).then_some(result)
}

fn load_projection<'tcx>(
    tcx: TyCtxt<'tcx>,
    key: normalization::Key<'tcx>,
) -> Option<normalization::Value<'tcx>> {
    let cache = tcx.query_system.on_disk_cache.as_ref()?;
    let query = &tcx
        .query_system
        .query_vtables
        .try_normalize_generic_arg_after_erasing_regions;
    if !eligible(query) || !key.value.as_type()?.has_aliases() {
        return None;
    }
    let (index, expected) = previous(tcx, query.dep_kind, &key)?;
    let ty: ty::Ty<'tcx> = tcx
        .dep_graph
        .with_query_deserialization(|| cache.try_load_query_value(tcx, index))?;
    let result: normalization::Value<'tcx> = Ok(ty.into());
    projected(key, result)?;
    // Verify the whole Result<GenericArg, NoSolution>, including its tag.
    let actual = tcx.with_stable_hashing_context(|mut hcx| hash_result(&mut hcx, &result));
    (actual == expected).then_some(result)
}

fn answer<T: Copy + Eq + std::fmt::Debug>(
    counts: &Counts,
    cached: Option<T>,
    provider: impl FnOnce(&Hooks) -> T,
) -> T {
    let hooks = HOOKS.get().unwrap();
    if let Some(value) = cached {
        if hooks.trace {
            counts.hits.fetch_add(1, Relaxed);
        }
        if !hooks.audit {
            return value;
        }
    }
    if hooks.trace {
        counts.runs.fetch_add(1, Relaxed);
    }
    let result = provider(hooks);
    if let Some(expected) = cached {
        assert_eq!(result, expected, "cached value differs from rustc");
    }
    result
}

fn dispatch<'tcx>(tcx: TyCtxt<'tcx>, key: instance::Key<'tcx>) -> instance::Value<'tcx> {
    let recovered = load(tcx, key);
    if HOOKS.get().unwrap().trace
        && matches!(recovered, Some(Ok(Some(instance))) if !instance.def_id().is_local())
    {
        FOREIGN.fetch_add(1, Relaxed);
    }
    answer(&INSTANCES, recovered, |hooks| (hooks.resolve)(tcx, key))
}

fn project<'tcx>(tcx: TyCtxt<'tcx>, key: normalization::Key<'tcx>) -> normalization::Value<'tcx> {
    answer(&PROJECTIONS, load_projection(tcx, key), |hooks| {
        (hooks.normalize)(tcx, key)
    })
}

pub fn report() {
    if !REPORT.swap(false, Relaxed) {
        return;
    }
    let audit = HOOKS.get().unwrap().audit;
    eprintln!("skyforge: typed foreign={}", FOREIGN.load(Relaxed));
    INSTANCES.report("instances", audit);
    PROJECTIONS.report("projections", audit);
}
