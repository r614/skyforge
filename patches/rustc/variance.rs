//! Share the successful steps of rustc's variance fixed point. A step is a
//! constraint ordinal and the lattice value it reached, never a compiler ID
//! or pointer. All constraint construction and map allocation stay local.
use super::*;
use std::collections::hash_map::DefaultHasher;
use std::hash::{Hash, Hasher};
use std::io::{self, Read, Write};
use std::path::{Path, PathBuf};
use std::time::Instant;
use std::{env, fs};

const MAX: usize = 32768;

fn key(cx: &SolveContext<'_, '_>) -> Option<PathBuf> {
    let root = PathBuf::from(
        env::var_os("SKYFORGE_FRONTEND_DIR").or_else(|| env::var_os("SKYFORGE_INTERNAL_STORE"))?,
    );
    if !root.is_absolute() {
        return None;
    }
    let mut key = DefaultHasher::new();
    env!("SKYFORGE_COMPILER_ID").hash(&mut key);
    cx.terms_cx.tcx.sess.opts.crate_name.hash(&mut key);
    cx.constraints.len().hash(&mut key);
    cx.solutions.len().hash(&mut key);
    // Collisions change work order only. At most 64 * 256 KiB per store.
    Some(
        root.join("variance-v1")
            .join(format!("{:02x}", key.finish() % 64)),
    )
}

fn load(path: &Path, variables: usize) -> io::Result<Vec<u8>> {
    let info = path.symlink_metadata()?;
    let max = (variables * 8) as u64;
    if !info.is_file() || info.len() > max || info.len() % 4 != 0 {
        return Err(io::ErrorKind::InvalidData.into());
    }
    let mut bytes = Vec::with_capacity(info.len() as usize);
    fs::File::open(path)?
        .take(max + 1)
        .read_to_end(&mut bytes)?;
    if bytes.len() as u64 != info.len() {
        return Err(io::ErrorKind::InvalidData.into());
    }
    Ok(bytes)
}

fn publish(path: &Path, steps: &[u8]) -> io::Result<()> {
    let dir = path.parent().unwrap();
    fs::create_dir_all(dir)?;
    if !dir.symlink_metadata()?.is_dir() {
        return Err(io::ErrorKind::InvalidInput.into());
    }
    // Readers don't take locks. A crashed writer leaves at most one
    // partial file per slot. The next writer can safely discard it.
    let lease = fs::File::options()
        .read(true)
        .write(true)
        .create(true)
        .truncate(false)
        .open(path.with_extension("lock"))?;
    lease.try_lock()?;
    let temp = path.with_extension("pending");
    match fs::remove_file(&temp) {
        Err(error) if error.kind() != io::ErrorKind::NotFound => return Err(error),
        _ => {}
    }
    let mut file = fs::File::create_new(&temp)?;
    let written = file.write_all(steps);
    drop(file);
    let result = written.and_then(|()| fs::rename(&temp, path));
    if result.is_err() {
        let _ = fs::remove_file(temp);
    }
    result
}

fn refine(cx: &mut SolveContext<'_, '_>, index: usize) -> Option<u32> {
    let Constraint {
        inferred: InferredIndex(i),
        variance,
    } = cx.constraints[index];
    let prev = cx.solutions[i];
    let next = glb(cx.evaluate(variance), prev);
    if next == prev {
        return None;
    }
    cx.solutions[i] = next;
    let tag = match next {
        ty::Covariant => 0,
        ty::Contravariant => 1,
        ty::Invariant => 2,
        ty::Bivariant => unreachable!(),
    };
    Some((index as u32) << 2 | tag)
}

// Index only the long-running problems. Linking consecutive uses in one
// vector avoids allocating one collection per generic parameter. If the
// index would grow too large, finish with the original scan instead.
fn propagate(cx: &mut SolveContext<'_, '_>, mut record: Option<&mut Vec<u8>>) -> usize {
    let count = cx.constraints.len();
    let mut first = vec![u32::MAX; cx.solutions.len()];
    let mut edges = Vec::with_capacity(count);
    let mut terms = Vec::new();
    for (i, c) in cx.constraints.iter().enumerate() {
        terms.push(c.variance);
        while let Some(term) = terms.pop() {
            match *term {
                ConstantTerm(_) => {}
                TransformTerm(left, right) => terms.extend([left, right]),
                InferredTerm(InferredIndex(v)) => {
                    if edges.len() == (count * 4).min(MAX * 4) {
                        return 0;
                    }
                    edges.push((i as u32, first[v]));
                    first[v] = (edges.len() - 1) as u32;
                }
            }
        }
    }
    let mut queued = vec![true; count];
    let mut work: Vec<_> = (0..count as u32).collect();
    let mut evaluations = 0;
    while let Some(index) = work.pop() {
        let i = index as usize;
        queued[i] = false;
        evaluations += 1;
        if let Some(word) = refine(cx, i) {
            if let Some(steps) = &mut record {
                steps.extend_from_slice(&word.to_le_bytes());
            }
            let InferredIndex(v) = cx.constraints[i].inferred;
            let mut edge = first[v];
            while edge != u32::MAX {
                let (user, next) = edges[edge as usize];
                if !std::mem::replace(&mut queued[user as usize], true) {
                    work.push(user);
                }
                edge = next;
            }
        }
    }
    evaluations
}

pub(super) fn run(cx: &mut SolveContext<'_, '_>) {
    let count = cx.constraints.len();
    let n = cx.solutions.len();
    if !(64..=MAX).contains(&n) || !(64..=MAX * 4).contains(&count) {
        return cx.solve();
    }
    let mode = env::var("SKYFORGE_VARIANCE").unwrap_or_default();
    let audit = (mode == "audit").then(|| cx.solutions.clone());
    let start = Instant::now();
    let mut steps = Vec::new();
    let mut path = None;
    let mut attempted = 0;
    let mut verified = 0;
    let mut worklist = 0;
    let mut passes = 0;
    let mut accepted = false;
    loop {
        // Many crates converge in one or two linear passes. Do not touch
        // the filesystem until we know a third pass is necessary.
        if passes == 2 && mode != "local" {
            if mode != "worklist" {
                path = key(cx);
            }
            if let Some(bytes) = path.as_ref().and_then(|p| load(p, n).ok()) {
                for entry in bytes.chunks_exact(4) {
                    let word = u32::from_le_bytes(entry.try_into().unwrap());
                    let index = (word >> 2) as usize;
                    if index >= count {
                        break;
                    }
                    attempted += 1;
                    let Some(actual) = refine(cx, index) else {
                        break;
                    };
                    steps.extend_from_slice(&actual.to_le_bytes());
                    if word != actual {
                        break;
                    }
                    verified += 1;
                }
                accepted = !bytes.is_empty() && verified * 4 == bytes.len();
            }
            if !accepted {
                worklist = propagate(cx, path.as_ref().map(|_| &mut steps));
            }
        }
        // Starting at the lang-item seeds, every step is a genuine descent
        // using rustc's current terms, xform and glb. Monotonicity keeps the
        // greatest solution below every intermediate vector. A complete
        // unchanged sweep establishes equality, even with corrupt hints.
        let mut changed = false;
        for index in 0..count {
            if let Some(word) = refine(cx, index) {
                changed = true;
                if path.is_some() {
                    steps.extend_from_slice(&word.to_le_bytes());
                }
            }
        }
        passes += 1;
        if !changed {
            break;
        }
        if accepted {
            // A valid prefix or a solution to a different problem need
            // not close this one. Don't fall back to quadratic rescans.
            accepted = false;
            worklist = propagate(cx, Some(&mut steps));
        }
    }
    let published =
        !accepted && !steps.is_empty() && path.is_some_and(|p| publish(&p, &steps).is_ok());
    let elapsed = start.elapsed();
    if let Some(initial) = audit {
        let actual = std::mem::replace(&mut cx.solutions, initial);
        cx.solve();
        assert_eq!(actual, cx.solutions, "variance result disagrees with rustc");
    }
    if env::var_os("SKYFORGE_TRACE").is_some() {
        eprintln!(
            "skyforge: variance variables={n} constraints={count} passes={passes} worklist={worklist} evaluations={} verified={verified} accepted={} published={} bytes={} solve_us={}",
            passes * count + attempted + worklist, u8::from(accepted), u8::from(published), steps.len(), elapsed.as_micros()
        );
    }
}
