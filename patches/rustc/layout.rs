//! Small, optional placement hints shared by compatible warm test crates.
//! A slot is just a routing hint. The partitioner validates every group
//! against the receiving compiler's own previous work products.
pub use crate::partitioning::groups::is_family;
use rustc_middle::dep_graph::WorkProductMap;
use rustc_session::IncrCompSession;
use std::env;
use std::fs::{self, File};
use std::hash::{DefaultHasher, Hash, Hasher};
use std::io::{Read, Write};
use std::os::windows::fs::{MetadataExt, OpenOptionsExt};
use std::path::{Path, PathBuf};

pub(crate) const NAMED: &str = "skyforge-groups-v2.bin";
const LINK: &str = "skyforge-link-v1.bin";
const REPARSE_POINT: u32 = 0x400;
const OPEN_REPARSE_POINT: u32 = 0x0020_0000;
const MAX_BYTES: u64 = 12 + 8192 * (25 + 2 + 2);

fn slot(products: &WorkProductMap, create: bool) -> Option<PathBuf> {
    if products.len() < 2 || products.len() >= 8192 {
        return None;
    }
    // Use the prepared session's private Cargo home. Never write to a
    // project directory selected by a source path or by a module name.
    let mut dir = PathBuf::from(env::var_os("CARGO_HOME")?);
    if !dir.is_absolute() {
        return None;
    }
    for component in ["", "skyforge", "layouts-v1"] {
        if !component.is_empty() {
            dir.push(component);
            if create {
                let _ = fs::create_dir(&dir);
            }
        }
        let meta = fs::symlink_metadata(&dir).ok()?;
        if !meta.is_dir() || meta.file_attributes() & REPARSE_POINT != 0 {
            return None;
        }
    }
    let names = products
        .items()
        .map(|(_, wp)| wp.cgu_name.as_str())
        .into_sorted_stable_ord();
    let mut h = DefaultHasher::new();
    names.hash(&mut h);
    Some(dir.join(format!("{:02x}.bin", h.finish() as u8)))
}

fn bytes(path: &Path) -> Option<Vec<u8>> {
    let mut f = File::options()
        .read(true)
        .custom_flags(OPEN_REPARSE_POINT)
        .open(path)
        .ok()?;
    let meta = f.metadata().ok()?;
    if !meta.is_file()
        || meta.file_attributes() & REPARSE_POINT != 0
        || !(12..=MAX_BYTES).contains(&meta.len())
    {
        return None;
    }
    let mut buf = vec![0; meta.len() as usize];
    f.read_exact(&mut buf).ok()?;
    buf.starts_with(b"SFGROUP2").then_some(buf)
}

/// Advisory only. A unit absent from the link baseline might need an
/// alias. Keep a fresh temporary until anchors() can validate the real
/// work product map. No hint selects a path or object for the linker.
pub fn original_names(old: &Path, units: usize) -> Option<std::collections::BTreeSet<String>> {
    crate::partitioning::groups::original_names(&bytes(&old.join(LINK))?, units)
}

pub(crate) fn lookup(products: &WorkProductMap) -> Option<Vec<u8>> {
    bytes(&slot(products, false)?)
}

/// Only the working session's verified layout identifies current groups.
/// Delta naming remembers one additional layout in the private session.
/// This extra layout is never published to the pool or used for codegen.
pub fn anchors(
    session: &IncrCompSession,
    products: &WorkProductMap,
    delta: bool,
) -> Option<std::collections::BTreeMap<String, String>> {
    use crate::partitioning::groups;
    let b = bytes(&session.new_session_directory.join(NAMED))?;
    let mut current = groups::anchors(&b, products)?;
    if !delta {
        for root in current.values_mut() {
            // A dedicated CGU already has a stable, disjoint name.
            if !is_family(root) {
                root.insert_str(0, "-g");
            }
        }
        return Some(current);
    }
    let saved = session
        .old_session_directory
        .as_ref()
        .and_then(|dir| bytes(&dir.join(LINK)))
        .and_then(|old| Some((groups::link_names(&old, &current)?, old)));
    let (names, baseline) = saved.unwrap_or_else(|| {
        for (name, root) in &mut current {
            root.clone_from(name);
        }
        (current, b)
    });
    File::create_new(session.new_session_directory.join(LINK))
        .ok()?
        .write_all(&baseline)
        .ok()?;
    Some(names)
}

/// A copy of an advisory grouping, held from codegen completion until
/// linking succeeds. No handle into the working session survives capture.
pub struct Pending {
    path: PathBuf,
    plan: Vec<u8>,
}

/// The compiler will rename its working directory before invoking LINK.
pub fn capture(session: Option<&IncrCompSession>, products: &WorkProductMap) -> Option<Pending> {
    if env::var("SKYFORGE_CGU_GROUPS").as_deref() != Ok("pool") {
        return None;
    }
    let plan = bytes(&session?.new_session_directory.join(NAMED))?;
    let path = slot(products, true)?;
    let pending = Pending { path, plan };
    pending.needed().then_some(pending)
}

impl Pending {
    fn needed(&self) -> bool {
        match fs::symlink_metadata(&self.path) {
            Ok(_) => bytes(&self.path).is_some_and(|old| old != self.plan),
            Err(e) => e.kind() == std::io::ErrorKind::NotFound,
        }
    }

    /// Each of 256 replaceable slots has at most one pending writer.
    /// A competing writer or interrupted publication can only cost a hit.
    pub fn publish(self) {
        let stage = self.path.with_extension("pending");
        let Ok(mut file) = File::create_new(&stage) else {
            return;
        };
        // A peer may have published this layout while we were linking.
        if !self.needed() {
            drop(file);
            let _ = fs::remove_file(stage);
            return;
        }
        let written = file.write_all(&self.plan).and_then(|_| file.flush());
        drop(file);
        if written
            .and_then(|_| fs::rename(&stage, &self.path))
            .is_err()
        {
            let _ = fs::remove_file(stage);
        } else if env::var_os("SKYFORGE_TRACE").is_some()
            || env::var_os("SKYFORGE_SESSION_TRACE").is_some()
        {
            eprintln!("skyforge: measurements layout_published=1");
        }
    }
}
