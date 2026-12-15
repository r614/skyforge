//! Optional diagnostic for cross-checkout invalidations. Observe only
//! after LLVM has submitted its work. The weak reference cannot prolong
//! the graph's lifetime or authorize a single query or work product.
use rustc_middle::dep_graph::{DepNode, SerializedDepGraph};
use rustc_middle::ty::TyCtxt;
use std::collections::BTreeMap;
use std::sync::{Arc, Mutex, Weak};

static PREVIOUS: Mutex<Weak<SerializedDepGraph>> = Mutex::new(Weak::new());

pub(crate) fn observe(graph: &Arc<SerializedDepGraph>) {
    if std::env::var("SKYFORGE_OBSERVE_CGUS").as_deref() == Ok("1") {
        *PREVIOUS.lock().unwrap() = Arc::downgrade(graph);
    }
}

/// Count the first observed red path in the old graph. A recomputed
/// unit can itself end up green. Its previous dependencies are still
/// informative. These observations are independent of LLVM's decision.
pub fn report(tcx: TyCtxt<'_>, nodes: impl Iterator<Item = DepNode>) {
    if std::env::var("SKYFORGE_OBSERVE_CGUS").as_deref() != Ok("1") {
        return;
    }
    let Some(old) = std::mem::take(&mut *PREVIOUS.lock().unwrap()).upgrade() else {
        return;
    };
    let mut paths = BTreeMap::<String, usize>::new();
    let mut dependencies = BTreeMap::<String, usize>::new();
    let mut green = 0;
    let mut total = 0;
    for root in nodes {
        total += 1;
        let was_green = tcx.dep_graph.is_green(&root);
        if was_green {
            green += 1;
        }
        let mut path = String::new();
        let mut node = &root;
        for level in 0..32 {
            if level > 0 {
                path.push('.');
            }
            path.push_str(&format!("{:?}", node.kind));
            if node.kind == rustc_middle::dep_graph::DepKind::crate_hash
                && let Some(id) = node.extract_def_id(tcx)
                && !id.is_local()
            {
                let name = tcx.crate_name(id.krate);
                if name
                    .as_str()
                    .bytes()
                    .all(|c| c.is_ascii_alphanumeric() || c == b'_')
                {
                    path.push('.');
                    path.push_str(name.as_str());
                }
            }
            let Some(index) = old.node_to_index_opt(node) else {
                path.push_str(".absent");
                break;
            };
            if !(level == 0 && was_green) && !tcx.dep_graph.is_red(node) {
                path.push_str(".unknown");
                break;
            }
            let Some(next) = old
                .edge_targets_from(index)
                .map(|edge| old.index_to_node(edge))
                .find(|other| tcx.dep_graph.is_red(other))
            else {
                break;
            };
            node = next;
            if level == 31 {
                path.push_str(".limit");
            }
        }
        if was_green {
            if node != &root {
                *dependencies.entry(path).or_default() += 1;
            }
        } else {
            *paths.entry(path).or_default() += 1;
        }
    }
    eprintln!("skyforge: measurements observed_cgus={total} observed_green={green}");
    for (path, count) in paths {
        eprintln!("skyforge: previous red path {count} {path}");
    }
    for (path, count) in dependencies {
        eprintln!("skyforge: previous red input {count} {path}");
    }
}
