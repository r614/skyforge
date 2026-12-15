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

/// Count one path per invalidated unit in the *old* graph. Query edges
/// are ordered. A red node can have multiple red inputs, and traversal
/// may have stopped at the first one. Missing or unknown is distinct.
pub fn report(tcx: TyCtxt<'_>, nodes: impl Iterator<Item = DepNode>) {
    if std::env::var("SKYFORGE_OBSERVE_CGUS").as_deref() != Ok("1") {
        return;
    }
    let Some(old) = std::mem::take(&mut *PREVIOUS.lock().unwrap()).upgrade() else {
        return;
    };
    let mut paths = BTreeMap::<String, usize>::new();
    let mut green = 0;
    let mut total = 0;
    for root in nodes {
        total += 1;
        if tcx.dep_graph.is_green(&root) {
            green += 1;
            continue;
        }
        let mut path = String::new();
        let mut node = &root;
        for level in 0..32 {
            if level > 0 {
                path.push('.');
            }
            path.push_str(&format!("{:?}", node.kind));
            let Some(index) = old.node_to_index_opt(node) else {
                path.push_str(".absent");
                break;
            };
            if !tcx.dep_graph.is_red(node) {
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
        *paths.entry(path).or_default() += 1;
    }
    eprintln!("skyforge: measurements observed_cgus={total} observed_green={green}");
    for (path, count) in paths {
        eprintln!("skyforge: previous red path {count} {path}");
    }
}
