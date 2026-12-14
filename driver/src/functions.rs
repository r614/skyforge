//! Let rustc validate and reuse single-function LLVM work products.
use rustc_attr_ir::Linkage;
use rustc_data_structures::either::Either;
use rustc_middle::{
    dep_graph::DepNode,
    mono::{CodegenUnit, CollectionMode, MonoItem, MonoItemPartitions, Visibility},
    queries,
    ty::{InstanceKind, TyCtxt},
};
use rustc_span::{def_id::LOCAL_CRATE, Symbol};
use std::sync::OnceLock;

static ORIGINAL: OnceLock<queries::Providers> = OnceLock::new();

pub fn install(providers: &mut queries::Providers) {
    // Reinstall on every fresh provider table. The worker's immutable argv
    // binds it to a single backend for the entire process.
    ORIGINAL.get_or_init(|| *providers);
    providers.collect_and_partition_mono_items = partition;
}

fn partition(tcx: TyCtxt<'_>, (): ()) -> MonoItemPartitions<'_> {
    let base = (ORIGINAL.get().unwrap().collect_and_partition_mono_items)(tcx, ());
    // Keep at least one item at home and stay inside the requested CGU count.
    // Prefer established placements to avoid one edit displacing another.
    let budget = tcx
        .sess
        .codegen_units()
        .as_usize()
        .saturating_sub(base.codegen_units.len())
        .min(4);
    if budget == 0
        || !tcx.dep_graph.is_fully_enabled()
        || tcx.sess.instrument_coverage()
        || tcx.sess.opts.cg.profile_generate.enabled()
        || tcx.sess.opts.cg.profile_use.is_some()
        || tcx.sess.opts.cg.linker_plugin_lto.enabled()
        || !tcx.sess.opts.unstable_opts.sanitizer.is_empty()
        || tcx.dep_graph.previous_work_products().is_empty()
    {
        return base;
    }
    // Read placement hints once. Avoid allocating a name for every function.
    let previous = tcx
        .dep_graph
        .previous_work_products()
        .items()
        .filter_map(|(_, product)| {
            let digits = product.cgu_name.strip_prefix("sf1")?;
            if digits.len() != 32 {
                return None;
            }
            u128::from_str_radix(digits, 16).ok()
        })
        .into_sorted_stable_ord();
    let entry = tcx.entry_fn(()).map(|(id, _)| id);
    let mut chosen = Vec::with_capacity(budget + 1);
    for unit in base.codegen_units {
        if unit.items().len() <= budget {
            continue;
        }
        for (&item, data) in unit.items() {
            let MonoItem::Fn(instance) = item else {
                continue;
            };
            let InstanceKind::Item(id) = instance.def else {
                continue;
            };
            if !id.is_local()
                || !instance.args.is_empty()
                || data.inlined
                || Some(id) == entry
                || !matches!(data.linkage, Linkage::Internal | Linkage::External)
                || item.explicit_linkage(tcx).is_some()
            {
                continue;
            }
            let key = u128::from_le_bytes(tcx.def_path_hash(id).0.to_le_bytes());
            let retained = previous.binary_search(&key).is_ok();
            let node = DepNode::construct(
                tcx,
                tcx.query_system.query_vtables.optimized_mir.dep_kind,
                &id,
            );
            if !retained && !tcx.dep_graph.is_red(&node) {
                continue;
            }

            let Some(helpers) = helpers(tcx, unit, item) else {
                continue;
            };
            chosen.push((!retained, key, item, helpers));
            chosen.sort_unstable_by(|a, b| a.0.cmp(&b.0).then(a.1.cmp(&b.1)));
            chosen.truncate(budget);
        }
    }
    if std::env::var_os("SKYFORGE_TRACE").is_some() {
        eprintln!(
            "skyforge: functions isolated={} retained={}",
            chosen.len(),
            chosen.iter().filter(|x| !x.0).count()
        );
    }
    if chosen.is_empty() {
        return base;
    }
    let mut exposed = Vec::new();
    for (_, _, _, plan) in &chosen {
        exposed.extend_from_slice(&plan.expose);
    }
    let mut units = Vec::with_capacity(base.codegen_units.len() + chosen.len());
    for old in base.codegen_units {
        let mut home = CodegenUnit::new(old.name());
        home.set_symbol_name(old.symbol_name());
        home.items_mut().reserve(old.items().len());
        if old.is_primary() {
            home.make_primary();
        }
        for (&item, &original) in old.items() {
            if let Some((_, key, _, helpers)) = chosen.iter().find(|x| x.2 == item) {
                let mut data = original;
                let name = format!("sf1{key:032x}");
                let mut unit = CodegenUnit::new(Symbol::intern(&name));
                unit.set_symbol_name(Symbol::intern(&rustc_symbol_mangling::mangle_cgu(
                    tcx,
                    LOCAL_CRATE,
                    Either::Right(&name),
                )));
                // Undo rustc's internalization for callers left in the home CGU.
                if data.linkage == Linkage::Internal {
                    data.linkage = Linkage::External;
                    data.visibility = Visibility::Hidden;
                }
                unit.items_mut().insert(item, data);
                for helper in &helpers.copies {
                    unit.items_mut().insert(*helper, old.items()[helper]);
                }
                unit.compute_size_estimate();
                units.push(unit);
            } else {
                let mut data = original;
                if exposed.contains(&item) && !data.inlined {
                    data.linkage = Linkage::External;
                    data.visibility = Visibility::Hidden;
                }
                home.items_mut().insert(item, data);
            }
        }
        home.compute_size_estimate();
        units.push(home);
    }
    units.sort_by(|a, b| a.name().as_str().cmp(b.name().as_str()));
    MonoItemPartitions {
        codegen_units: tcx.arena.alloc_from_iter(units),
        ..base
    }
}

struct Dependencies<'tcx> {
    copies: Vec<MonoItem<'tcx>>,
    expose: Vec<MonoItem<'tcx>>,
}

// Follow rustc's UsedItems edges through LocalCopy instances. Keep other
// roots at home. Restore hidden external linkage only for ordinary functions
// that rustc internalized after partitioning.
fn helpers<'tcx>(
    tcx: TyCtxt<'tcx>,
    home: &CodegenUnit<'tcx>,
    root: MonoItem<'tcx>,
) -> Option<Dependencies<'tcx>> {
    let mut expose = Vec::new();
    let mut queue = vec![root];
    let mut index = 0;
    while index < queue.len() {
        let MonoItem::Fn(instance) = queue[index] else {
            return None;
        };
        index += 1;
        let (used, _) = tcx
            .items_of_instance((instance, CollectionMode::UsedItems))
            .ok()?;
        for edge in used {
            let Some(data) = home.items().get(&edge.node) else {
                continue;
            };
            if data.linkage == Linkage::External || queue.contains(&edge.node) {
                continue;
            }
            if data.linkage != Linkage::Internal || queue.len() + expose.len() >= 17 {
                return None;
            }
            if data.inlined {
                queue.push(edge.node);
            } else if matches!(edge.node, MonoItem::Fn(_))
                && edge.node.explicit_linkage(tcx).is_none()
            {
                if !expose.contains(&edge.node) {
                    expose.push(edge.node);
                }
            } else {
                return None;
            }
        }
    }
    queue.remove(0);
    Some(Dependencies {
        copies: queue,
        expose,
    })
}
