//! Split edited definitions before rustc internalizes symbols. A definition
//! can have several monomorphizations. Keep them together, since editing
//! their common body normally invalidates all of them. Names are placement
//! hints only. Rustc still validates the complete CGU and ThinLTO imports.
use super::*;

const PREFIX: &str = "sff1";
const LIMIT: usize = 4;
// Avoid adding object and ThinLTO traffic to already small partitions.
const MIN_ROOTS: usize = 64;

pub(in super::super) fn family_key(name: &str) -> Option<u128> {
    let digits = name.strip_prefix(PREFIX)?;
    if digits.len() != 32 {
        return None;
    }
    u128::from_str_radix(digits, 16).ok()
}

struct Candidate {
    index: usize,
    id: DefId,
    key: u128,
    retained: bool,
}

pub(in super::super) fn reserve<'tcx>(
    cx: &PartitioningCx<'_, 'tcx>,
    units: &mut [CodegenUnit<'tcx>],
    cap: usize,
) -> Vec<CodegenUnit<'tcx>> {
    let tcx = cx.tcx;
    if !supported(tcx) || env::var("SKYFORGE_CGU_ISOLATION").as_deref() == Ok("one") {
        return Vec::new();
    }
    let mode = env::var("SKYFORGE_FUNCTIONS");
    let automatic = match mode.as_deref() {
        Ok("1") => false,
        Ok("auto" | "single") => true,
        Err(env::VarError::NotPresent) if cfg!(skyforge_partition) => true,
        _ => return Vec::new(),
    };
    if automatic
        && (env::var("SKYFORGE_SESSION_DRIVER").as_deref() != Ok("1")
            || tcx.sess.opts.optimize == rustc_session::config::OptLevel::No)
    {
        return Vec::new();
    }
    let old = tcx.dep_graph.previous_work_products();
    if old.is_empty() {
        return Vec::new();
    }
    let previous = old
        .items()
        .filter_map(|(_, product)| family_key(&product.cgu_name))
        .into_sorted_stable_ord();
    if automatic && previous.is_empty() && !units.iter().any(|unit| unit.items().len() > MIN_ROOTS)
    {
        return Vec::new();
    }
    // Limit displacement at a full partition. Grow by at most one merge
    // per edit and leave at least three quarters of the budget to rustc.
    let single = mode.as_deref() == Ok("single");
    let budget = if units.len() >= cap {
        if cap < 4 {
            return Vec::new();
        }
        (cap / 4).min(LIMIT).min(previous.len() + 1)
    } else {
        (cap - units.len()).min(LIMIT)
    };
    let budget = if single { 1 } else { budget };
    let entry = tcx.entry_fn(()).map(|(id, _)| id);
    let mut candidates = Vec::new();
    for (index, unit) in units.iter().enumerate() {
        if unit.items().len() < 2 {
            continue;
        }
        // A retained placement and a new red definition can belong to
        // the same original unit. Keep both without collecting every
        // dirty monomorphization in large builds.
        let mut best: Option<Candidate> = None;
        let start = candidates.len();
        let can_split = !automatic || unit.items().len() > MIN_ROOTS;
        if !can_split && previous.is_empty() {
            continue;
        }
        for (&item, data) in unit.items() {
            let MonoItem::Fn(instance) = item else {
                continue;
            };
            let InstanceKind::Item(id) = instance.def else {
                continue;
            };
            if data.inlined || Some(id) == entry || data.linkage != Linkage::External {
                continue;
            }
            let key = u128::from_le_bytes(tcx.def_path_hash(id).0.to_le_bytes());
            let retained = previous.binary_search(&key).is_ok();
            if !retained {
                if !can_split
                    || candidates.len() - start >= budget
                    || best.as_ref().is_some_and(|b| b.key <= key)
                {
                    continue;
                }
                let node = DepNode::construct(
                    tcx,
                    tcx.query_system.query_vtables.optimized_mir.dep_kind,
                    &id,
                );
                if !tcx.dep_graph.is_red(&node) {
                    continue;
                }
            }
            if !matches!(tcx.def_kind(id), DefKind::Fn | DefKind::AssocFn) {
                continue;
            }
            let attrs = tcx.codegen_instance_attrs(instance.def);
            if attrs.contains_extern_indicator() || attrs.flags.contains(CodegenFnAttrFlags::NAKED)
            {
                continue;
            }
            let candidate = Candidate {
                index,
                id,
                key,
                retained,
            };
            if !retained {
                best = Some(candidate);
            } else if !candidates[start..].iter().any(|c: &Candidate| c.key == key) {
                candidates.push(candidate);
            }
        }
        if candidates.len() - start < budget {
            candidates.extend(best);
        }
    }
    candidates.sort_unstable_by_key(|c| (!c.retained, c.key, c.index));
    let mut reserved = Vec::new();
    let mut retained = 0;
    let mut instances = 0;
    for c in candidates {
        if reserved.len() == budget {
            break;
        }
        let name = Symbol::intern(&format!("{PREFIX}{:032x}", c.key));
        if units
            .iter()
            .chain(&reserved)
            .any(|unit| unit.name() == name)
        {
            continue;
        }
        let minimum = if automatic && !c.retained {
            MIN_ROOTS
        } else {
            1
        };
        if let Some((new, count)) = split(cx, &mut units[c.index], c.id, name, minimum) {
            reserved.push(new);
            retained += usize::from(c.retained);
            instances += count;
        }
    }
    if env::var_os("SKYFORGE_TRACE").is_some() {
        let moved = reserved.len();
        eprintln!("skyforge: families split={moved} retained={retained} instances={instances}");
    }
    reserved
}

fn split<'tcx>(
    cx: &PartitioningCx<'_, 'tcx>,
    home: &mut CodegenUnit<'tcx>,
    id: DefId,
    name: Symbol,
    minimum: usize,
) -> Option<(CodegenUnit<'tcx>, usize)> {
    let selected = |item| matches!(item, MonoItem::Fn(f) if f.def == InstanceKind::Item(id));
    if home
        .items()
        .iter()
        .filter(|(item, data)| !data.inlined && !selected(**item))
        .nth(minimum - 1)
        .is_none()
        || !ordinary(cx.tcx, home)
    {
        return None;
    }
    let mut moved = FxIndexSet::default();
    let mut kept = FxIndexSet::default();
    let mut roots = 0;
    for (&item, data) in home.items() {
        if data.inlined {
            continue;
        }
        let dst = if selected(item) {
            if data.linkage != Linkage::External {
                return None;
            }
            roots += 1;
            &mut moved
        } else {
            &mut kept
        };
        get_reachable_inlined_items(cx.tcx, item, cx.usage_map, dst);
    }
    if roots == 0 {
        return None;
    }
    for item in moved.iter().chain(&kept) {
        let data = home.items().get(item)?;
        if !data.inlined || data.linkage != Linkage::Internal {
            return None;
        }
    }
    // Preserve insertion order. Local copies needed by both sides remain
    // private to each side. Leave all linkage choices to internalize_symbols.
    let mut new = CodegenUnit::new(name);
    home.items_mut().retain(|&item, data| {
        if data.inlined {
            if moved.contains(&item) {
                new.items_mut().insert(item, *data);
                return kept.contains(&item);
            }
        } else if selected(item) {
            new.items_mut().insert(item, *data);
            return false;
        }
        true
    });
    home.compute_size_estimate();
    new.compute_size_estimate();
    Some((new, roots))
}
