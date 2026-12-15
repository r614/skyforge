//! Capacity hints for empty lookup tables in the pinned compiler.
//! Every definition, resolution and pattern still follows rustc's normal
//! insertion path, including all duplicate and consistency checks.
use super::{NodeMap, Resolver};
use std::env;

pub(super) struct Hint {
    initial: usize,
    partial: usize,
    owners: usize,
    patterns: usize,
    blocks: usize,
}

fn reserve<T>(map: &mut NodeMap<T>, hint: usize) -> usize {
    if hint == 0 || !map.is_empty() {
        return 0;
    }
    *map = NodeMap::with_capacity(hint);
    hint
}

pub(super) fn hint(r: &mut Resolver<'_, '_>) {
    if r.skyforge_hint.is_some() || !r.tcx.sess.opts.test || r.tcx.sess.opts.incremental.is_none() {
        return;
    }
    let (partial, all, large) = match env::var("SKYFORGE_CAPACITY").as_deref() {
        Ok("measure") => (false, false, false),
        Ok("partial") => (true, false, false),
        Ok("all") => (true, true, false),
        Ok("large") => (true, true, true),
        _ => return,
    };
    // Use only the identifiers already assigned to this fragment. Avoid
    // sizing small crates speculatively and bound the extra allocations.
    let initial = r.next_node_id.as_usize();
    let nodes = if initial < 16384 {
        0
    } else {
        initial.min(1 << 20)
    };
    let limit = nodes.min(1 << 18);
    let more = if all { nodes } else { 0 };
    let hints = if large {
        [limit, limit / 16, limit / 8, limit / 64]
    } else {
        [
            if partial { nodes / 4 } else { 0 },
            more / 128,
            more / 32,
            more / 128,
        ]
    };
    r.skyforge_hint = Some(Hint {
        initial,
        partial: reserve(&mut r.partial_res_map, hints[0]),
        owners: reserve(&mut r.owners, hints[1]),
        patterns: reserve(&mut r.pat_span_map, hints[2]),
        blocks: reserve(&mut r.block_map, hints[3]),
    });
}

impl Hint {
    pub(super) fn report(&self, r: &Resolver<'_, '_>) {
        if env::var_os("SKYFORGE_TRACE").is_none()
            && env::var_os("SKYFORGE_SESSION_TRACE").is_none()
        {
            return;
        }
        eprintln!(
            "skyforge: measurements initial_nodes={} final_nodes={} partial_hint={} partial_entries={} owner_hint={} owner_entries={} pattern_hint={} pattern_entries={} block_hint={} block_entries={}",
            self.initial,
            r.next_node_id.as_usize(),
            self.partial,
            r.partial_res_map.len(),
            self.owners,
            r.owners.len(),
            self.patterns,
            r.pat_span_map.len(),
            self.blocks,
            r.block_map.len()
        );
    }
}
