//! Cache a demanded diagnostic path map under rustc's own incremental node.
//! A hit requires green dependencies and the full typed result fingerprint.
extern crate rustc_hashes;
use self::rustc_hashes::Hash64;
use super::green::{eligible, previous};
use rustc_middle::{
    dep_graph::hash_result,
    query::{erase, on_disk_cache::CacheEncoder, QueryCache},
    ty::{codec::TyEncoder, TyCtxt},
    util::Providers,
};
use rustc_span::def_id::{DefId, DefIdMap, DefPathHash, StableCrateId};
use std::{cell::Cell, env, sync::OnceLock, time::Instant};

type Paths = DefIdMap<DefId>;
type Groups = Vec<(DefPathHash, StableCrateId, Vec<Hash64>)>;
const MAX_PATHS: usize = 16_384;
const MAX_GROUPS: usize = 1_024;
type Calculate = for<'tcx> fn(TyCtxt<'tcx>, ()) -> Paths;
type Encode = for<'tcx> fn(TyCtxt<'tcx>, &mut CacheEncoder<'tcx>);

struct Hooks {
    calculate: Calculate,
    encode: Encode,
    audit: bool,
    trace: bool,
}
static HOOKS: OnceLock<Hooks> = OnceLock::new();

// rustc closes the previous mmap before calling encode_query_values. Keep
// just the decoded stable hashes until that point, on the compiler thread
// created for this session (rustc_interface::util::run_in_thread_pool_with_globals).
// If encoding runs on a different thread, simply regroup the current map.
// On error the thread exits and drops the payload. No TyCtxt data survives.
thread_local! {
    static VERIFIED: Cell<Option<Groups>> = const { Cell::new(None) };
}

pub fn install(providers: &mut Providers) {
    let audit = match env::var("SKYFORGE_VISIBLE_PATHS").as_deref() {
        Ok("1") => false,
        Ok("audit") => true,
        Err(env::VarError::NotPresent)
            if env::var_os("SKYFORGE_SESSION_DRIVER").as_deref() == Some("1".as_ref()) =>
        {
            false
        }
        _ => return,
    };
    let trace = env::var_os("SKYFORGE_TRACE").is_some();
    let calculate = providers.queries.visible_parent_map;
    let encode = providers.hooks.encode_query_values;
    let old = HOOKS.get_or_init(|| Hooks {
        calculate,
        encode,
        trace,
        audit,
    });
    if old.trace == trace
        && old.audit == audit
        && std::ptr::fn_addr_eq(old.calculate, calculate)
        && std::ptr::fn_addr_eq(old.encode, encode)
    {
        VERIFIED.take();
        providers.queries.visible_parent_map = provide;
        providers.hooks.encode_query_values = save;
    }
}

// A directory or re-export can have many children from one crate. Store
// the parent and child crate once. Do not serialize session-local indices.
fn pack(tcx: TyCtxt<'_>, paths: &Paths) -> Option<Groups> {
    let entries = paths
        .items()
        .map(|(&child, &parent)| (tcx.def_path_hash(parent), tcx.def_path_hash(child)))
        .into_sorted_stable_ord();
    let mut groups = Vec::new();
    for group in
        entries.chunk_by(|(p, a), (q, b)| p == q && a.stable_crate_id() == b.stable_crate_id())
    {
        if groups.len() == MAX_GROUPS {
            return None;
        }
        let (parent, first) = group[0];
        groups.push((
            parent,
            first.stable_crate_id(),
            group.iter().map(|(_, child)| child.local_hash()).collect(),
        ));
    }
    Some(groups)
}

fn unpack(tcx: TyCtxt<'_>, groups: &Groups) -> Option<Paths> {
    if groups.is_empty() || groups.len() > MAX_GROUPS {
        return None;
    }
    let count: usize = groups.iter().map(|(_, _, children)| children.len()).sum();
    if count == 0 || count > MAX_PATHS {
        return None;
    }
    // def_path_hash_to_def_id assumes the crate is already loaded.
    {
        let crates = tcx.untracked().stable_crate_ids.read();
        for (parent, krate, children) in groups {
            if children.is_empty()
                || !crates.contains_key(&parent.stable_crate_id())
                || !crates.contains_key(krate)
            {
                return None;
            }
        }
    }
    let mut paths = Paths::with_capacity(count);
    for (parent, krate, children) in groups {
        let parent = tcx.def_path_hash_to_def_id(*parent)?;
        for hash in children {
            let child = tcx.def_path_hash_to_def_id(DefPathHash::new(*krate, *hash))?;
            paths.try_insert(child, parent).ok()?;
        }
    }
    Some(paths)
}

fn save<'tcx>(tcx: TyCtxt<'tcx>, encoder: &mut CacheEncoder<'tcx>) {
    let hooks = HOOKS.get().unwrap();
    (hooks.encode)(tcx, encoder);
    let query = &tcx.query_system.query_vtables.visible_parent_map;
    if !eligible(query) {
        return;
    }
    query.cache.for_each(&mut |_, value, index| {
        let paths: &Paths = erase::restore_val(*value);
        if paths.is_empty() || paths.len() > MAX_PATHS {
            return;
        }
        let start = hooks.trace.then(Instant::now);
        let before = encoder.position();
        let cached = VERIFIED.take();
        let forwarded = cached.is_some();
        let Some(groups) = cached.or_else(|| pack(tcx, paths)) else {
            return;
        };
        encoder.encode_query_value(index, &groups);
        if let Some(start) = start {
            eprintln!(
                "skyforge: measurements path_offset={before} path_forwarded={} path_bytes={} path_save_us={}",
                u8::from(forwarded),
                encoder.position() - before,
                start.elapsed().as_micros()
            );
        }
    });
}

fn load(tcx: TyCtxt<'_>) -> Option<Paths> {
    let cache = tcx.query_system.on_disk_cache.as_ref()?;
    let query = &tcx.query_system.query_vtables.visible_parent_map;
    if !eligible(query) {
        return None;
    }
    let (index, expected) = previous(tcx, query.dep_kind, &())?;
    let (result, groups) = tcx.dep_graph.with_query_deserialization(|| {
        let groups = cache.try_load_query_value(tcx, index)?;
        Some((unpack(tcx, &groups)?, groups))
    })?;
    let actual = tcx.with_stable_hashing_context(|mut hcx| hash_result(&mut hcx, &result));
    if actual != expected {
        if HOOKS.get().unwrap().trace {
            eprintln!("skyforge: measurements path_mismatch=1");
        }
        return None;
    }
    VERIFIED.set(Some(groups));
    Some(result)
}

fn provide(tcx: TyCtxt<'_>, (): ()) -> Paths {
    let hooks = HOOKS.get().unwrap();
    let start = hooks.trace.then(Instant::now);
    let saved = load(tcx);
    let lookup = start.map(|s| s.elapsed().as_micros()).unwrap_or_default();
    let restored = saved.is_some() && !hooks.audit;
    let audited = saved.is_some() && hooks.audit;
    let result = match saved {
        None => (hooks.calculate)(tcx, ()),
        Some(previous) if hooks.audit => {
            let result = (hooks.calculate)(tcx, ());
            assert!(
                result == previous,
                "diagnostic path cache disagrees with rustc"
            );
            result
        }
        Some(result) => result,
    };
    if let Some(start) = start {
        eprintln!("skyforge: measurements path_entries={} path_restored={} path_audited={} path_lookup_us={lookup} path_total_us={}",
            result.len(), u8::from(restored), u8::from(audited), start.elapsed().as_micros());
    }
    result
}
