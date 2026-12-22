//! One private CGU for the last edited function in a full partition.
//! Runs after rustc's ordinary merging and before its internalization pass.
//! No previous data is treated as proof that an object can be reused.
use super::*;
use rustc_middle::dep_graph::DepNode;
use rustc_middle::mir::TerminatorKind;
use rustc_structures::CrateType;
use std::env;

const PREFIX: &str = "sfi1";

#[path = "families.rs"]
mod families;
pub(super) use families::{LIMIT as FAMILY_LIMIT, family_key, reserve};

struct Choice<'tcx> {
    index: usize,
    item: MonoItem<'tcx>,
    key: u128,
    retained: bool,
}

fn select<'tcx>(tcx: TyCtxt<'tcx>, units: &[CodegenUnit<'tcx>]) -> Option<Choice<'tcx>> {
    // Keep a single placement hint in the name of the published work
    // product. Deleted definitions, incompatible histories and cold
    // compiles need no sidecar, lifetime management or interprocess lock.
    let old = tcx.dep_graph.previous_work_products();
    if old.is_empty() {
        return None;
    }
    let hints = old
        .items()
        .filter_map(|(_, wp)| {
            let hex = wp.cgu_name.strip_prefix(PREFIX)?;
            if hex.len() != 32 {
                return None;
            }
            u128::from_str_radix(hex, 16).ok()
        })
        .into_sorted_stable_ord();
    if hints.len() > 1 {
        return None;
    }
    let entry = tcx.entry_fn(()).map(|(id, _)| id);
    let mut selected = None;
    for (index, unit) in units.iter().enumerate() {
        for (&item, data) in unit.items() {
            let MonoItem::Fn(instance) = item else {
                continue;
            };
            let InstanceKind::Item(id) = instance.def else {
                continue;
            };
            if data.inlined || !id.is_local() || !instance.args.is_empty() || Some(id) == entry {
                continue;
            }
            let hash = || u128::from_le_bytes(tcx.def_path_hash(id).0.to_le_bytes());
            let key = if let Some(&prev) = hints.first() {
                if prev != hash() {
                    continue;
                }
                prev
            } else {
                let node = DepNode::construct(
                    tcx,
                    tcx.query_system.query_vtables.optimized_mir.dep_kind,
                    &id,
                );
                if !tcx.dep_graph.is_red(&node) {
                    continue;
                }
                hash()
            };
            if !matches!(tcx.def_kind(id), DefKind::Fn | DefKind::AssocFn)
                || data.linkage != Linkage::External
            {
                continue;
            }
            let attrs = tcx.codegen_instance_attrs(instance.def);
            if attrs.contains_extern_indicator() || attrs.flags.contains(CodegenFnAttrFlags::NAKED)
            {
                continue;
            }
            if selected.is_some() {
                return None;
            }
            selected = Some(Choice {
                index,
                item,
                key,
                retained: !hints.is_empty(),
            });
        }
    }
    selected
}

// Rustc can undo normal internalization when a new cross-unit caller
// appears. It cannot do that for explicit linkage on *either* side of
// the cut. Assembly can also have dependencies outside the usage map.
pub(super) fn ordinary<'tcx>(tcx: TyCtxt<'tcx>, unit: &CodegenUnit<'tcx>) -> bool {
    for item in unit.items().keys() {
        if item.explicit_linkage(tcx).is_some() {
            return false;
        }
        let instance = match *item {
            MonoItem::GlobalAsm(..) => return false,
            MonoItem::Static(..) => continue,
            MonoItem::Fn(instance) => instance,
        };
        match instance.def {
            InstanceKind::Item(_) | InstanceKind::Shim(_) => {}
            _ => return false,
        }
        if tcx
            .instance_mir(instance.def)
            .basic_blocks
            .iter()
            .any(|bb| matches!(bb.terminator().kind, TerminatorKind::InlineAsm { .. }))
        {
            return false;
        }
    }
    true
}

pub(super) fn supported(tcx: TyCtxt<'_>) -> bool {
    let opts = &tcx.sess.opts;
    // Restrict non-test placement to local primary Cargo targets. An
    // rlib can export generic instances to consumers, so keep rustc's
    // ordinary visibility and internalization pass after the split.
    if !opts.test
        && !(matches!(tcx.crate_types(), [CrateType::Executable | CrateType::Rlib])
            && opts.optimize != rustc_session::config::OptLevel::No
            && env::var_os("SKYFORGE_SESSION_DRIVER").as_deref() == Some("1".as_ref())
            && env::var_os("CARGO_PRIMARY_PACKAGE").as_deref() == Some("1".as_ref())
            && !tcx.crate_name(LOCAL_CRATE).as_str().starts_with("build_script_"))
    {
        return false;
    }
    opts.incremental.is_some()
        && opts.target_triple.to_string() == env!("SKYFORGE_HOST")
        && tcx.dep_graph.is_fully_enabled()
        && !tcx.sess.instrument_coverage()
        && opts.unstable_opts.codegen_backend.is_none()
        && !opts.unstable_opts.human_readable_cgu_names
        && !opts.cg.profile_generate.enabled()
        && opts.cg.profile_use.is_none()
        && opts.cg.profile_sample_use.is_none()
        && !opts.cg.linker_plugin_lto.enabled()
        && tcx.sess.sanitizers().is_empty()
        && opts.unstable_opts.offload.is_empty()
}

pub(super) fn place<'tcx>(
    cx: &PartitioningCx<'_, 'tcx>,
    units: &mut [CodegenUnit<'tcx>],
    contents: &mut UnordMap<Symbol, Vec<Symbol>>,
) {
    let tcx = cx.tcx;
    if !tcx.sess.opts.test
        || env::var("SKYFORGE_CGU_ISOLATION").as_deref() != Ok("one")
        || !supported(tcx)
        || units.len() < 2
        || units.len() != tcx.sess.codegen_units().as_usize()
    {
        return;
    }
    let Some(Choice {
        index,
        item,
        key,
        retained,
    }) = select(tcx, units)
    else {
        return;
    };
    let home = &units[index];
    if !home
        .items()
        .iter()
        .any(|(&root, data)| root != item && !data.inlined)
        || !ordinary(tcx, home)
    {
        return;
    }
    // Follow rustc's own local-copy edges from both sides of the cut.
    // Keep a private copy in each unit when both sides use an inline item.
    let mut needed = FxIndexSet::default();
    get_reachable_inlined_items(tcx, item, cx.usage_map, &mut needed);
    let mut kept = FxIndexSet::default();
    for (&root, data) in home.items() {
        if !data.inlined && root != item {
            get_reachable_inlined_items(tcx, root, cx.usage_map, &mut kept);
        }
    }
    if kept.contains(&item) {
        return;
    }
    let marker = Symbol::intern(&format!("{PREFIX}{key:032x}"));
    let mut isolated = CodegenUnit::new(marker);
    isolated.items_mut().insert(item, home.items()[&item]);
    for &copy in &needed {
        let Some(&data) = home.items().get(&copy) else {
            return;
        };
        if !data.inlined || data.linkage != Linkage::Internal {
            return;
        }
        isolated.items_mut().insert(copy, data);
    }
    isolated.compute_size_estimate();

    // Stay within the requested count. Only two home groups change.
    // The recipient is independent of the size of the edited function.
    // Preserve rustc's item order and tie-break by the original group name.
    let Some((recipient, _)) = units
        .iter()
        .enumerate()
        .filter(|(i, _)| *i != index)
        .min_by(|(_, a), (_, b)| {
            a.size_estimate()
                .cmp(&b.size_estimate())
                .then_with(|| a.name().as_str().cmp(b.name().as_str()))
        })
    else {
        return;
    };
    // A duplicate root would need a linkage decision. Only coalesce
    // duplicate local copies as rustc's ordinary merger does.
    if !ordinary(tcx, &units[recipient])
        || home.items().iter().any(|(key, src)| {
            units[recipient]
                .items()
                .get(key)
                .is_some_and(|dst| !src.inlined || !dst.inlined)
        })
    {
        return;
    }
    let mut rest = std::mem::replace(&mut units[index], isolated);
    rest.items_mut().retain(|root, data| {
        *root != item && (!data.inlined || !needed.contains(root) || kept.contains(root))
    });
    let dst = &mut units[recipient];
    dst.items_mut().append(rest.items_mut());
    dst.compute_size_estimate();
    // The merged name includes the identity of the removed function, so
    // this group cannot alias rustc's original unmodified merged group.
    let mut names = contents.remove(&rest.name()).unwrap();
    names.push(marker);
    contents.get_mut(&dst.name()).unwrap().append(&mut names);
    if env::var_os("SKYFORGE_TRACE").is_some() || env::var_os("SKYFORGE_SESSION_TRACE").is_some() {
        eprintln!(
            "skyforge: measurements isolated_cgu=1 retained_cgu={} inline_copies={}",
            u8::from(retained),
            needed.len()
        );
    }
}
