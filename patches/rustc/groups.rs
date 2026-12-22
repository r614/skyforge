//! Preserve a prior grouping of current modules across changes in MIR size.
//! Never substitutes a previous item, query result, or native object.
use super::*;
#[cfg(windows)]
use crate::layout::{self, NAMED};
#[cfg(target_os = "linux")]
const NAMED: &str = "skyforge-groups-v2.bin";
use rustc_middle::dep_graph::{DepNode, WorkProduct, WorkProductId, WorkProductMap};
#[cfg(windows)]
use std::collections::BTreeMap;
use std::env;
use std::fs::File;
use std::io::{Read, Write};
#[cfg(windows)]
use std::os::windows::fs::{MetadataExt, OpenOptionsExt};
#[cfg(target_os = "linux")]
use std::os::unix::fs::OpenOptionsExt;

const FILE: &str = "skyforge-groups-v1.bin";
const MAGIC: &[u8; 8] = b"SFGROUP1";
const MAGIC_NAMED: &[u8; 8] = b"SFGROUP2";
const CANDIDATE: &str = "skyforge-candidate-v1.bin";
const COST: &str = "skyforge-lto-v1.bin";
// The pinned compiler uses base-36 fixed-width names for its 128-bit hashes.
const NAME: usize = 25;
const MAX_INPUTS: usize = 8192;
fn hint(path: std::path::PathBuf) -> std::io::Result<File> {
    let mut opts = File::options();
    opts.read(true);
    #[cfg(windows)]
    opts.custom_flags(0x0020_0000); // OPEN_REPARSE_POINT
    // x86_64 Linux O_NOFOLLOW | O_NONBLOCK. A FIFO must never stall rustc.
    #[cfg(target_os = "linux")]
    opts.custom_flags(0o400000 | 0o4000);
    let file = opts.open(path)?;
    #[cfg(windows)]
    if file.metadata()?.file_attributes() & 0x400 != 0 {
        return Err(std::io::ErrorKind::InvalidData.into());
    }
    Ok(file)
}

pub(super) struct Plan {
    // Positions in rustc's sorted, pre-merge list. Only used for encoding.
    positions: UnordMap<Symbol, u16>,
    names: Vec<Symbol>,
    reused: bool,
    changes: Changes,
}

#[derive(Default)]
struct Changes {
    added: usize,
    removed: usize,
    focused: bool,
    colocated: usize,
    shared: bool,
}

fn byte_len(inputs: usize, groups: usize, named: bool) -> usize {
    MAGIC.len() + 4 + 2 * (inputs + groups) + if named { inputs * NAME } else { 0 }
}

// A recorded merge plan implies a full partition. The remaining objects
// must fit both the absolute and fractional limits used by reserve().
fn group_cap(total: usize, dedicated: usize) -> Option<usize> {
    (dedicated <= isolation::FAMILY_LIMIT.min(total / 4)).then(|| total - dedicated)
}

pub fn is_family(name: &str) -> bool {
    isolation::family_key(name).is_some()
}

// Check the entire partition before mutating any compiler state. Every
// input must occur exactly once. The proposed group names must reproduce
// rustc's own previous work-product names, including all unmerged units.
fn read<'tcx>(
    tcx: TyCtxt<'tcx>,
    units: &[CodegenUnit<'tcx>],
    cap: usize,
    named: bool,
    _pool: bool,
    callers: Option<&UsageMap<'tcx>>,
) -> Option<(Vec<Vec<u16>>, Changes)> {
    let old = tcx.incr_comp_session?.old_session_directory.as_ref()?;
    let products = tcx.dep_graph.previous_work_products();
    // An rlib's separate metadata work product consumes no codegen unit.
    // Subtract only the exact rustc-defined key and name.
    let metadata = WorkProduct::METADATA_WORKPRODUCT_CGU_NAME;
    let has_metadata = products
        .get(&WorkProductId::from_cgu_name(metadata))
        .is_some_and(|wp| wp.cgu_name == metadata);
    let codegen_count = products.len() - usize::from(has_metadata);
    if codegen_count != tcx.sess.codegen_units().as_usize() {
        return None;
    }
    // Dedicated function objects live outside the merge plan. Check each
    // identity before subtracting it from the prior group's count.
    let dedicated = products.items().filter(|(id, wp)| {
        is_family(&wp.cgu_name)
            && **id == WorkProductId::from_cgu_name(&wp.cgu_name)
    }).count();
    let previous_cap = group_cap(codegen_count, dedicated)?;
    if previous_cap.abs_diff(cap) > isolation::FAMILY_LIMIT {
        return None;
    }
    let local = hint(old.join(if named { NAMED } else { FILE }));
    let (bytes, shared) = match local {
        Ok(mut file) => {
            let meta = file.metadata().ok()?;
            let len = usize::try_from(meta.len()).ok()?;
            if !meta.is_file()
                || len < 12
                || len > byte_len(MAX_INPUTS, previous_cap, named)
            {
                return None;
            }
            let mut bytes = vec![0; len];
            file.read_exact(&mut bytes).ok()?;
            (bytes, false)
        }
        #[cfg(windows)]
        Err(e) if _pool && e.kind() == std::io::ErrorKind::NotFound => {
            (layout::lookup(products)?, true)
        }
        Err(_) => return None,
    };
    let symbols: Vec<_> = units.iter().map(|unit| unit.name()).collect();
    let current: Vec<_> = symbols.iter().map(|s| s.as_str()).collect();
    let (mut layout, previous) =
        decode(&bytes, &current, named, products, previous_cap, |_, _| {})?;
    let mut changes = Changes::default();
    if named && previous != current {
        changes = align(&mut layout, units, &previous, &current, callers)?;
    }
    // Preserve the other groups on the first split and on its removal.
    // Rerunning the full greedy merger can displace almost every object.
    let size = |group: &Vec<u16>| {
        group.iter().map(|&id| units[id as usize].size_estimate()).sum::<usize>()
    };
    while layout.len() > cap {
        let smallest = layout.iter().enumerate().min_by_key(|(_, g)| size(g))?.0;
        let extra = layout.remove(smallest);
        layout.iter_mut().min_by_key(|g| size(g))?.extend(extra);
    }
    while layout.len() < cap {
        let item = layout.iter_mut().filter(|g| g.len() > 1)
            .min_by_key(|g| size(g))?.pop()?;
        layout.push(vec![item]);
    }
    changes.shared = shared;
    Some((layout, changes))
}

/// Recover the first constituent of each current group. Its name can
/// remain stable even when rustc's hash of all group members changes.
#[cfg(windows)]
pub(crate) fn anchors(bytes: &[u8], products: &WorkProductMap) -> Option<BTreeMap<String, String>> {
    // Dedicated objects never enter the merge plan. Verify them against
    // rustc's completed map and let each keep its own stable name.
    let dedicated = products
        .items()
        .map(|(_, wp)| wp.cgu_name.as_str())
        .filter(|name| is_family(name))
        .into_sorted_stable_ord();
    let cap = group_cap(products.len(), dedicated.len())?;
    let mut result = BTreeMap::new();
    for name in dedicated {
        let id = WorkProductId::from_cgu_name(name);
        products.get(&id).filter(|wp| wp.cgu_name == name)?;
        result.insert(name.to_owned(), name.to_owned());
    }
    decode(bytes, &[], true, products, cap, |key, first| {
        result.insert(key.to_owned(), first.to_owned());
    })?;
    (result.len() == products.len()).then_some(result)
}

#[cfg(windows)]
pub(crate) fn original_names(
    bytes: &[u8],
    units: usize,
) -> Option<std::collections::BTreeSet<String>> {
    // The journal asks before all work products exist. A bounded layout
    // can suggest which ordinary objects need temporary names. anchors()
    // still verifies the real map before assigning any name.
    let recorded = u16::from_le_bytes(bytes.get(10..12)?.try_into().ok()?) as usize;
    let cap = group_cap(units, units.checked_sub(recorded)?)?;
    let mut names = std::collections::BTreeSet::new();
    parse(bytes, &[], true, cap, |key, _| {
        names.insert(key.to_owned());
        Some(())
    })?;
    Some(names)
}

/// The original layout can only suggest temporary filenames. Its
/// entire set of roots must agree with the verified current partition.
/// Refuse aliases that would collide with a different current object.
#[cfg(windows)]
pub(crate) fn link_names(
    baseline: &[u8],
    current: &BTreeMap<String, String>,
) -> Option<BTreeMap<String, String>> {
    let dedicated = current.keys().filter(|key| is_family(key)).count();
    let cap = group_cap(current.len(), dedicated)?;
    let mut by_root = BTreeMap::new();
    parse(baseline, &[], true, cap, |key, first| {
        by_root.insert(first.to_owned(), key.to_owned());
        Some(())
    })?;
    let mut mapped = BTreeMap::new();
    for (key, first) in current {
        if is_family(key) {
            if key != first {
                return None;
            }
            mapped.insert(key.clone(), key.clone());
            continue;
        }
        let alias = by_root.remove(first)?;
        if alias != *key && current.contains_key(&alias) {
            return None;
        }
        mapped.insert(key.clone(), alias);
    }
    by_root.is_empty().then_some(mapped)
}

fn decode<'a>(
    bytes: &'a [u8],
    current: &[&'a str],
    named: bool,
    products: &WorkProductMap,
    cap: usize,
    mut visit: impl FnMut(&str, &str),
) -> Option<(Vec<Vec<u16>>, Vec<&'a str>)> {
    parse(bytes, current, named, cap, |name, first| {
        let id = WorkProductId::from_cgu_name(name);
        products.get(&id).filter(|wp| wp.cgu_name == name)?;
        visit(name, first);
        Some(())
    })
}

fn parse<'a>(
    bytes: &'a [u8],
    current: &[&'a str],
    named: bool,
    cap: usize,
    mut visit: impl FnMut(&str, &str) -> Option<()>,
) -> Option<(Vec<Vec<u16>>, Vec<&'a str>)> {
    if bytes.len() < 12 || cap < 2 {
        return None;
    }
    let inputs = u16::from_le_bytes([bytes[8], bytes[9]]) as usize;
    if !bytes.starts_with(if named { MAGIC_NAMED } else { MAGIC })
        || inputs <= cap
        || inputs > MAX_INPUTS
        || (!named && inputs != current.len())
        || u16::from_le_bytes([bytes[10], bytes[11]]) as usize != cap
        || bytes.len() != byte_len(inputs, cap, named)
    {
        return None;
    }
    let mut rest = &bytes[12..];
    let previous = if named {
        let (table, tail) = rest.split_at(inputs * NAME);
        rest = tail;
        let names: Vec<_> = table
            .chunks_exact(NAME)
            .map(|name| std::str::from_utf8(name).ok())
            .collect::<Option<_>>()?;
        if !names.windows(2).all(|p| p[0] < p[1]) || !names.iter().all(|s| valid_name(s)) {
            return None;
        }
        names
    } else {
        current.to_vec()
    };
    let mut words = rest
        .chunks_exact(2)
        .map(|b| u16::from_le_bytes([b[0], b[1]]));
    let mut layout = Vec::with_capacity(cap);
    let mut seen = vec![false; inputs];
    let mut names = Vec::new();
    let mut visited = UnordSet::default();
    let mut unique = |name: &str, first: &str| {
        visited
            .insert(WorkProductId::from_cgu_name(name))
            .then_some(())?;
        visit(name, first)
    };
    for _ in 0..cap {
        let n = words.next()? as usize;
        if n == 0 || n > words.len() {
            return None;
        }
        let mut group = Vec::with_capacity(n);
        names.clear();
        for id in words.by_ref().take(n) {
            let i = id as usize;
            if std::mem::replace(seen.get_mut(i)?, true) {
                return None;
            }
            group.push(id);
            names.push(previous[i]);
        }
        let first = names[0];
        if names.len() == 1 {
            unique(first, first)?;
        } else {
            names.sort_unstable();
            let key = CodegenUnit::mangle_name(&names.join("--"));
            unique(&key, first)?;
        }
        layout.push(group);
    }
    if words.len() != 0 || seen.contains(&false) {
        return None;
    }
    Some((layout, previous))
}

fn valid_name(name: &str) -> bool {
    name.len() == NAME
        && name
            .bytes()
            .all(|c| c.is_ascii_digit() || c.is_ascii_lowercase())
}

/// Translate old positions to today's units only after reproducing all
/// prior work-product names. Never turn strings from disk into symbols.
fn align<'tcx>(
    groups: &mut [Vec<u16>],
    units: &[CodegenUnit<'tcx>],
    previous: &[&str],
    current: &[&str],
    callers: Option<&UsageMap<'tcx>>,
) -> Option<Changes> {
    let mut added = Vec::new();
    let mut next = vec![None; previous.len()];
    for (i, name) in current.iter().enumerate() {
        if let Ok(old) = previous.binary_search(name) {
            next[old] = Some(i as u16);
        } else {
            added.push(i as u16);
        }
    }
    let removed = next.iter().filter(|p| p.is_none()).count();
    // Keep changes local. Leave broad repartitioning to rustc.
    if added.len() + removed > 16 || removed == previous.len() {
        return None;
    }
    let mut changes = Changes {
        added: added.len(),
        removed,
        ..Changes::default()
    };
    for group in groups.iter_mut() {
        group.retain_mut(|i| {
            if let Some(new) = next[*i as usize] {
                *i = new;
                true
            } else {
                false
            }
        });
    }
    // Fill holes first, then append additions to the smallest group. If
    // a singleton disappeared, split a large group to keep the same cap.
    let size = |g: &[u16]| {
        g.iter()
            .map(|&id| units[id as usize].size_estimate())
            .sum::<usize>()
    };
    for i in 0..groups.len() {
        if groups[i].is_empty() {
            let id = if let Some(id) = added.pop() {
                id
            } else {
                groups
                    .iter_mut()
                    .filter(|g| g.len() > 1)
                    .max_by_key(|g| size(g))?
                    .pop()?
            };
            groups[i].push(id);
        }
    }
    for id in added {
        let parent = callers.and_then(|users| caller_group(id, groups, units, users));
        if let Some(parent) = parent {
            groups[parent].push(id);
            changes.colocated += 1;
        } else {
            groups.iter_mut().min_by_key(|g| size(g))?.push(id);
        }
    }
    Some(changes)
}

// A newly extracted helper can share the group of its sole direct user.
// Avoid perturbing another module just because its group happens to be
// small. Ambiguous, recursive and inlined callers use ordinary placement.
fn caller_group<'tcx>(
    id: u16,
    groups: &[Vec<u16>],
    units: &[CodegenUnit<'tcx>],
    users: &UsageMap<'tcx>,
) -> Option<usize> {
    let new = &units[id as usize];
    let mut caller = None;
    for (&item, data) in new.items() {
        if data.inlined {
            continue;
        }
        for &user in users.get_user_items(item) {
            if caller.is_some_and(|old| old != user) {
                return None;
            }
            caller = Some(user);
        }
    }
    let caller = caller?;
    let parent = groups.iter().position(|group| {
        group.iter().any(|&i| {
            units[i as usize]
                .items()
                .get(&caller)
                .is_some_and(|d| !d.inlined)
        })
    })?;
    let combined = new.size_estimate()
        + groups[parent]
            .iter()
            .map(|&i| units[i as usize].size_estimate())
            .sum::<usize>();
    let total = units.iter().map(|u| u.size_estimate()).sum::<usize>();
    (combined <= 2 * total.div_ceil(groups.len())).then_some(parent)
}

fn changed_module(tcx: TyCtxt<'_>, units: &[CodegenUnit<'_>]) -> Option<u16> {
    let mut changed = None;
    for (index, unit) in units.iter().enumerate() {
        if unit.items().iter().any(|(&item, data)| {
            let MonoItem::Fn(instance) = item else {
                return false;
            };
            let InstanceKind::Item(id) = instance.def else {
                return false;
            };
            !data.inlined
                && id.is_local()
                && instance.args.is_empty()
                && tcx.dep_graph.is_red(&DepNode::construct(
                    tcx,
                    tcx.query_system.query_vtables.optimized_mir.dep_kind,
                    &id,
                ))
                && matches!(tcx.def_kind(id), DefKind::Fn | DefKind::AssocFn)
        }) {
            if changed.is_some() {
                return None;
            }
            changed = Some(index as u16);
        }
    }
    changed
}

// Both observations belong to the same finalized rustc session. They
// only inform placement. Neither can make a query or an object reusable.
fn observation<const N: usize>(path: std::path::PathBuf) -> Option<[u8; N]> {
    let mut file = hint(path).ok()?;
    let meta = file.metadata().ok()?;
    if !meta.is_file() || meta.len() != N as u64 {
        return None;
    }
    let mut bytes = [0; N];
    file.read_exact(&mut bytes).ok()?;
    Some(bytes)
}

// Wait for a repeated edit to the *same* source module and evidence
// that LLVM selected at least a quarter of the units for optimization.
// This avoids moving code just because a module was touched once.
fn feedback(tcx: TyCtxt<'_>, units: &[CodegenUnit<'_>], cap: usize) -> Option<u16> {
    let session = tcx.incr_comp_session?;
    let old = session.old_session_directory.as_ref()?;
    let id = changed_module(tcx, units)?;
    let name = units[id as usize].name();
    let bytes = name.as_str().as_bytes();
    File::create_new(session.new_session_directory.join(CANDIDATE))
        .and_then(|mut f| f.write_all(bytes))
        .ok()?;
    if observation::<NAME>(old.join(CANDIDATE))? != bytes {
        return None;
    }
    let costs = observation::<8>(old.join(COST))?;
    let optimized = u32::from_le_bytes(costs[..4].try_into().unwrap()) as usize;
    let copied = u32::from_le_bytes(costs[4..].try_into().unwrap()) as usize;
    (optimized + copied == cap && optimized >= cap.div_ceil(4).max(2)).then_some(id)
}

// Move one module out of a combined group. Only one other group changes.
fn focus(id: u16, units: &[CodegenUnit<'_>], groups: &mut [Vec<u16>]) -> bool {
    let Some(from) = groups.iter().position(|g| g.len() > 1 && g.contains(&id)) else {
        return false;
    };
    // Bound growth as edits rotate. Include all inline copies when
    // estimating both sides so that no set of promotions can keep
    // accumulating modules in the last few groups without a limit.
    let size = |g: &[u16]| {
        g.iter()
            .map(|&i| units[i as usize].size_estimate())
            .sum::<usize>()
    };
    let Some((to, target)) = groups
        .iter()
        .enumerate()
        .filter(|(i, g)| *i != from && g.len() > 1)
        .min_by_key(|(_, g)| size(g))
    else {
        return false;
    };
    let total = units.iter().map(|u| u.size_estimate()).sum::<usize>();
    if size(target) + size(&groups[from]) - units[id as usize].size_estimate()
        > 2 * total.div_ceil(groups.len())
    {
        return false;
    }
    let mut moved = std::mem::replace(&mut groups[from], vec![id]);
    moved.retain(|&i| i != id);
    groups[to].append(&mut moved);
    true
}

// A small generic-only upstream unit may export all its instances to one
// caller unit. ThinLocal can otherwise reoptimize both whenever one of the
// instances changes. Use rustc's own CGU merge before internalization. This
// is a placement policy only. No LLVM import or object is assumed reusable.
fn single_importer<'tcx>(
    cx: &PartitioningCx<'_, 'tcx>,
    units: &[CodegenUnit<'tcx>],
    index: usize,
) -> Option<(usize, usize, DefId)> {
    let source = &units[index];
    if source.items().len() > 128 {
        return None;
    }
    let mut family = None;
    let mut roots = 0;
    let mut destination = None;
    let mut edges = 0;
    for (&item, data) in source.items() {
        if data.inlined {
            continue;
        }
        let MonoItem::Fn(instance) = item else {
            return None;
        };
        let InstanceKind::Item(id) = instance.def else {
            return None;
        };
        if id.is_local()
            || instance.args.is_empty()
            || data.linkage != Linkage::External
            || family.replace(id).is_some_and(|old| old != id)
            || !matches!(cx.tcx.def_kind(id), DefKind::Fn | DefKind::AssocFn)
        {
            return None;
        }
        roots += 1;
        for user in cx.usage_map.get_user_items(item) {
            edges += 1;
            if edges > 128 {
                return None;
            }
            let mut found = false;
            for (i, unit) in units.iter().enumerate() {
                if i == index || !unit.items().contains_key(user) {
                    continue;
                }
                if destination.replace(i).is_some_and(|old| old != i) {
                    return None;
                }
                found = true;
            }
            if !found {
                return None;
            }
        }
    }
    let dst = destination?;
    let family = family?;
    if !(2..=16).contains(&roots)
        || cx.tcx.codegen_fn_attrs(family).inline == InlineAttr::Never
        || units[dst].items().len() > 256
        || !isolation::ordinary(cx.tcx, source)
        || !isolation::ordinary(cx.tcx, &units[dst])
    {
        return None;
    }
    Some((dst, roots, family))
}

// Mirror rustc's sorted two-unit name. A previous placement is a hint,
// never a key for accepting a cached computation.
fn prior_merge(tcx: TyCtxt<'_>, a: Symbol, b: Symbol) -> bool {
    let mut names = [a.as_str(), b.as_str()];
    names.sort_unstable();
    let name = CodegenUnit::mangle_name(&names.join("--"));
    let name: &str = &name;
    tcx.dep_graph
        .previous_work_products()
        .get(&WorkProductId::from_cgu_name(name))
        .is_some_and(|wp| wp.cgu_name == name)
}

fn merge_imports<'tcx>(
    cx: &PartitioningCx<'_, 'tcx>,
    units: &mut Vec<CodegenUnit<'tcx>>,
    contents: &mut UnordMap<Symbol, Vec<Symbol>>,
    eager: bool,
) {
    let tcx = cx.tcx;
    if !(3..=32).contains(&units.len())
        || !cx.tcx.sess.opts.test
        || cx.tcx.sess.lto() != rustc_session::config::Lto::ThinLocal
        || !isolation::supported(cx.tcx)
    {
        return;
    }
    if env::var_os("SKYFORGE_FUNCTIONS").as_deref() == Some("0".as_ref())
        || env::var_os("SKYFORGE_CGU_ISOLATION").as_deref() == Some("one".as_ref())
        || env::var_os("CARGO_PRIMARY_PACKAGE").as_deref() != Some("1".as_ref())
        || env::var_os("SKYFORGE_SESSION_DRIVER").as_deref() != Some("1".as_ref())
        || (!eager && tcx.dep_graph.previous_work_products().is_empty())
    {
        return;
    }
    // Prefer an established placement. New placements require the
    // imported definition itself to change, even if the caller is red.
    let mut candidate = None;
    for i in 0..units.len() {
        let Some((dst, roots, family)) = single_importer(cx, units, i) else {
            continue;
        };
        let keep = !eager && prior_merge(tcx, units[i].name(), units[dst].name());
        if eager || keep {
            candidate = Some((i, dst, roots, keep));
            break;
        }
        let node = DepNode::construct(
            tcx,
            tcx.query_system.query_vtables.optimized_mir.dep_kind,
            &family,
        );
        if candidate.is_none() && tcx.dep_graph.is_red(&node) {
            candidate = Some((i, dst, roots, false));
        }
    }
    if let Some((i, dst, roots, keep)) = candidate {
        let mut src = units.remove(i);
        let dst = &mut units[dst - usize::from(i < dst)];
        dst.items_mut().append(src.items_mut());
        dst.compute_size_estimate();
        let mut names = contents.remove(&src.name()).unwrap();
        contents.get_mut(&dst.name()).unwrap().append(&mut names);
        if env::var_os("SKYFORGE_TRACE").is_some() {
            eprintln!("skyforge: measurements merged_instances={roots} kept_import={}", u8::from(keep));
        }
    }
}

pub(super) fn prepare<'tcx>(
    cx: &PartitioningCx<'_, 'tcx>,
    units: &mut Vec<CodegenUnit<'tcx>>,
    contents: &mut UnordMap<Symbol, Vec<Symbol>>,
    cap: usize,
) -> Option<Plan> {
    let tcx = cx.tcx;
    let mode = match env::var("SKYFORGE_CGU_GROUPS") {
        Ok(mode) => mode,
        Err(env::VarError::NotPresent) if cfg!(skyforge_partition) => "auto".to_owned(),
        _ => return None,
    };
    if !cfg!(windows) && matches!(mode.as_str(), "pool" | "feedback") {
        return None;
    }
    if matches!(mode.as_str(), "imports" | "auto") && units.len() <= cap {
        merge_imports(cx, units, contents, mode == "imports");
        return None;
    }
    let named = match mode.as_str() {
        "keep" | "record" => false,
        "adapt" | "focus" | "caller" | "feedback" | "pool" | "imports" | "auto" => true,
        _ => return None,
    };
    if cap < 2
        || units.len() <= cap
        || units.len() > MAX_INPUTS
        || !isolation::supported(tcx)
        || (named && units.iter().any(|u| !valid_name(u.name().as_str())))
        || env::var("SKYFORGE_CGU_ISOLATION").as_deref() == Ok("one")
        || units.iter().any(|u| {
            u.items().iter().any(|(item, data)| {
                matches!(item, MonoItem::GlobalAsm(..))
                    || (!data.inlined
                        && (data.linkage != Linkage::External
                            || item.explicit_linkage(tcx).is_some()))
            })
        })
    {
        return None;
    }
    let positions = units
        .iter()
        .enumerate()
        .map(|(i, unit)| (unit.name(), i as u16))
        .collect();
    let mut plan = Plan {
        positions,
        names: if named {
            units.iter().map(|unit| unit.name()).collect()
        } else {
            Vec::new()
        },
        reused: false,
        changes: Changes::default(),
    };
    if mode == "record" {
        return Some(plan);
    }
    let pool = mode == "pool";
    let candidate = if mode == "feedback" || pool {
        feedback(tcx, units, cap)
    } else {
        None
    };
    let callers =
        matches!(mode.as_str(), "caller" | "feedback" | "pool" | "imports" | "auto").then_some(cx.usage_map);
    let Some((mut layout, mut changes)) = read(tcx, units, cap, named, pool, callers) else {
        return Some(plan);
    };
    if changes.added == 0 && changes.removed == 0 {
        let selected = if mode == "focus" {
            changed_module(tcx, units)
        } else {
            candidate
        };
        changes.focused = selected.is_some_and(|id| focus(id, units, &mut layout));
    }

    // Keep all of today's initial groups intact. Concatenating in the
    // recorded order handles duplicate private inline copies in exactly
    // the order of the original merges. Normal naming and internalization
    // still follow, including rustc's dependency checks and LLVM key checks.
    let mut input: Vec<_> = units.drain(..).map(Some).collect();
    for group in layout {
        let mut dst = input[group[0] as usize].take().unwrap();
        for &id in &group[1..] {
            let mut src = input[id as usize].take().unwrap();
            dst.items_mut().append(src.items_mut());
            contents.remove(&src.name());
            contents.get_mut(&dst.name()).unwrap().push(src.name());
        }
        dst.compute_size_estimate();
        units.push(dst);
    }
    plan.reused = true;
    plan.changes = changes;
    Some(plan)
}

impl Plan {
    pub(super) fn save(
        self,
        tcx: TyCtxt<'_>,
        units: &[CodegenUnit<'_>],
        contents: &UnordMap<Symbol, Vec<Symbol>>,
    ) {
        let inputs = self.positions.len();
        let named = !self.names.is_empty();
        let expected = byte_len(inputs, units.len(), named);
        let mut bytes = Vec::with_capacity(expected);
        bytes.extend_from_slice(if named { MAGIC_NAMED } else { MAGIC });
        bytes.extend_from_slice(&(inputs as u16).to_le_bytes());
        bytes.extend_from_slice(&(units.len() as u16).to_le_bytes());
        for name in &self.names {
            bytes.extend_from_slice(name.as_str().as_bytes());
        }
        let mut put = |v: usize| bytes.extend_from_slice(&(v as u16).to_le_bytes());
        for unit in units {
            let group = contents.get(&unit.name()).unwrap();
            put(group.len());
            for member in group {
                put(*self.positions.get(member).unwrap() as usize);
            }
        }
        // This file follows rustc's private working directory through its
        // normal publication or rollback. A failed or partial write is a miss.
        let saved = bytes.len() == expected
            && tcx.incr_comp_session.is_some_and(|s| {
                File::create_new(
                    s.new_session_directory
                        .join(if named { NAMED } else { FILE }),
                )
                .and_then(|mut file| file.write_all(&bytes))
                .is_ok()
            });
        if env::var_os("SKYFORGE_TRACE").is_some()
            || env::var_os("SKYFORGE_SESSION_TRACE").is_some()
        {
            eprintln!(
                "skyforge: measurements group_inputs={inputs} group_count={} plan_reused={} plan_bytes={}",
                units.len(),
                u8::from(self.reused),
                if saved { expected } else { 0 }
            );
            if named {
                if self.changes.shared {
                    eprintln!("skyforge: measurements layout_shared=1");
                }
                eprintln!(
                    "skyforge: measurements added_inputs={} removed_inputs={} focused_module={}",
                    self.changes.added,
                    self.changes.removed,
                    u8::from(self.changes.focused)
                );
                if self.changes.colocated > 0 {
                    eprintln!(
                        "skyforge: measurements colocated_inputs={}",
                        self.changes.colocated
                    );
                }
            }
        }
    }
}
