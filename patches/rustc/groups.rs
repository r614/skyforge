//! Preserve a prior grouping of current modules across changes in MIR size.
//! Never substitutes a previous item, query result, or native object.
use super::*;
use rustc_middle::dep_graph::WorkProductId;
use std::env;
use std::fs::File;
use std::io::{Read, Write};
use std::os::windows::fs::{MetadataExt, OpenOptionsExt};

const FILE: &str = "skyforge-groups-v1.bin";
const MAGIC: &[u8; 8] = b"SFGROUP1";
const MAX_INPUTS: usize = 8192;
const OPEN_REPARSE_POINT: u32 = 0x0020_0000;
const REPARSE_POINT: u32 = 0x400;

pub(super) struct Plan {
    // Positions in rustc's sorted, pre-merge list. Only used for encoding.
    positions: UnordMap<Symbol, u16>,
    reused: bool,
}

fn byte_len(inputs: usize, groups: usize) -> usize {
    MAGIC.len() + 4 + 2 * (inputs + groups)
}

// Check the entire partition before mutating any compiler state. Every
// input must occur exactly once. The proposed group names must reproduce
// rustc's own previous work-product names, including all unmerged units.
fn read(tcx: TyCtxt<'_>, units: &[CodegenUnit<'_>], cap: usize) -> Option<Vec<u16>> {
    let old = tcx.incr_comp_session?.old_session_directory.as_ref()?;
    let products = tcx.dep_graph.previous_work_products();
    if products.len() != cap {
        return None;
    }
    let mut file = File::options()
        .read(true)
        .custom_flags(OPEN_REPARSE_POINT)
        .open(old.join(FILE))
        .ok()?;
    let meta = file.metadata().ok()?;
    let len = byte_len(units.len(), cap);
    if !meta.is_file() || meta.file_attributes() & REPARSE_POINT != 0 || meta.len() != len as u64 {
        return None;
    }
    let mut bytes = vec![0; len];
    file.read_exact(&mut bytes).ok()?;
    if !bytes.starts_with(MAGIC) {
        return None;
    }
    let mut words = bytes[MAGIC.len()..]
        .chunks_exact(2)
        .map(|b| u16::from_le_bytes([b[0], b[1]]));
    if words.next()? as usize != units.len() || words.next()? as usize != cap {
        return None;
    }
    let layout: Vec<_> = words.collect();
    let mut rest = layout.as_slice();
    let mut seen = vec![false; units.len()];
    let symbols: Vec<_> = units.iter().map(|unit| unit.name()).collect();
    let mut names = Vec::new();
    let mut visited = UnordSet::default();
    let mut known = |name: &str| {
        let id = WorkProductId::from_cgu_name(name);
        products.get(&id).is_some_and(|wp| wp.cgu_name == name) && visited.insert(id)
    };
    for _ in 0..cap {
        let (&n, tail) = rest.split_first()?;
        let (group, tail) = tail.split_at_checked(n as usize)?;
        if n == 0 {
            return None;
        }
        rest = tail;
        names.clear();
        for &id in group {
            let i = id as usize;
            if std::mem::replace(seen.get_mut(i)?, true) {
                return None;
            }
            names.push(symbols[i].as_str());
        }
        let valid = if names.len() == 1 {
            known(names[0])
        } else {
            names.sort_unstable();
            known(&CodegenUnit::mangle_name(&names.join("--")))
        };
        if !valid {
            return None;
        }
    }
    if !rest.is_empty() || seen.contains(&false) {
        return None;
    }
    Some(layout)
}

pub(super) fn prepare<'tcx>(
    tcx: TyCtxt<'tcx>,
    units: &mut Vec<CodegenUnit<'tcx>>,
    contents: &mut UnordMap<Symbol, Vec<Symbol>>,
    cap: usize,
) -> Option<Plan> {
    let keep = match env::var("SKYFORGE_CGU_GROUPS").as_deref() {
        Ok("keep") => true,
        Ok("record") => false,
        _ => return None,
    };
    if cap < 2
        || units.len() <= cap
        || units.len() > MAX_INPUTS
        || !isolation::supported(tcx)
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
        reused: false,
    };
    if !keep {
        return Some(plan);
    }
    let Some(layout) = read(tcx, units, cap) else {
        return Some(plan);
    };

    // Keep all of today's initial groups intact. Concatenating in the
    // recorded order handles duplicate private inline copies in exactly
    // the order of the original merges. Normal naming and internalization
    // still follow, including rustc's dependency checks and LLVM key checks.
    let mut input: Vec<_> = units.drain(..).map(Some).collect();
    let mut rest = layout.as_slice();
    while let Some((&n, tail)) = rest.split_first() {
        let (group, tail) = tail.split_at(n as usize);
        rest = tail;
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
        let expected = byte_len(inputs, units.len());
        let mut bytes = Vec::with_capacity(expected);
        bytes.extend_from_slice(MAGIC);
        let mut put = |v: usize| bytes.extend_from_slice(&(v as u16).to_le_bytes());
        put(inputs);
        put(units.len());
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
                File::create_new(s.new_session_directory.join(FILE))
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
        }
    }
}
