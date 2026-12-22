//! Diagnostic only. Observe the unmodified LLVM split, compare the
//! serialized input and ThinLTO keys, then check the actual object.
//! Never use these observations to change optimization or linking.
use super::*;
use std::collections::{BTreeMap, BTreeSet};
use std::fs::File;
use std::io::Read;
use std::os::windows::fs::{MetadataExt, OpenOptionsExt};

const LIMIT: usize = 4096;
const KEYS: &str = "thin-lto-past-keys.bin";
static CURRENT: Mutex<Option<Audit>> = Mutex::new(None);

#[derive(Default)]
struct Audit {
    previous: BTreeSet<String>,
    checked_units: usize,
    assembly: usize,
    other: usize,
    red: usize,
    green: usize,
    copies: usize,
    equal: usize,
    same_key: usize,
    objects: BTreeMap<String, File>,
}

pub(super) fn enabled() -> bool {
    env::var("SKYFORGE_OBSERVE_CGUS").as_deref() == Ok("1")
        && (env::var_os("SKYFORGE_TRACE").is_some()
            || env::var_os("SKYFORGE_SESSION_TRACE").is_some())
}

fn name_ok(name: &str) -> bool {
    stage::is_family(name)
        || (name.len() == 25
            && name
                .bytes()
                .all(|b| b.is_ascii_digit() || b.is_ascii_lowercase()))
}

pub(super) fn begin(tcx: TyCtxt<'_>) {
    if !enabled() {
        return;
    }
    let mut audit = Audit::default();
    let products = tcx.dep_graph.previous_work_products();
    if products.len() <= LIMIT {
        for name in products
            .items()
            .map(|(_, p)| p.cgu_name.as_str())
            .into_sorted_stable_ord()
        {
            if !name_ok(name) {
                continue;
            }
            if let Some(p) = products.get(&WorkProductId::from_cgu_name(name)) {
                if p.cgu_name == name
                    && p.saved_files.len() == 1
                    && p.saved_files
                        .get("o")
                        .is_some_and(|file| *file == format!("{name}.o"))
                {
                    audit.previous.insert(name.to_owned());
                }
            }
        }
    }
    assert!(CURRENT.lock().unwrap().replace(audit).is_none());
}

// MIR can contain assembler directives which reopen files during codegen.
// Count units containing these operations separately, including imported
// instantiations. Never attempt to query MIR for an intrinsic or vtable.
pub(super) fn inspect(tcx: TyCtxt<'_>, name: Symbol) {
    use rustc_middle::{mir::TerminatorKind, mono::MonoItem, ty::InstanceKind};
    let mut assembly = false;
    let mut other = false;
    tcx.dep_graph.with_ignore(|| {
        for item in tcx.codegen_unit(name).items().keys() {
            let f = match *item {
                MonoItem::GlobalAsm(_) => {
                    assembly = true;
                    continue;
                }
                MonoItem::Static(_) => continue,
                MonoItem::Fn(f) => f,
            };
            if !matches!(f.def, InstanceKind::Item(_) | InstanceKind::Shim(_)) {
                other = true;
                continue;
            }
            if tcx
                .instance_mir(f.def)
                .basic_blocks
                .iter()
                .any(|block| matches!(block.terminator().kind, TerminatorKind::InlineAsm { .. }))
            {
                assembly = true;
            }
        }
    });
    let mut slot = CURRENT.lock().unwrap();
    if let Some(a) = slot.as_mut() {
        a.checked_units += 1;
        a.assembly += assembly as usize;
        a.other += other as usize;
    }
}

fn open(path: &Path) -> Option<File> {
    let file = File::options()
        .read(true)
        .share_mode(1 | 4)
        .custom_flags(0x0020_0000)
        .open(path)
        .ok()?;
    let meta = file.metadata().ok()?;
    (meta.is_file() && meta.file_attributes() & 0x400 == 0 && meta.len() != 0).then_some(file)
}

fn keys(root: &Path) -> Option<BTreeMap<String, String>> {
    let mut text = String::new();
    open(&root.join(KEYS))?
        .take(1024 * 1024 + 1)
        .read_to_string(&mut text)
        .ok()?;
    if text.len() > 1024 * 1024 || !text.ends_with('\n') {
        return None;
    }
    let mut keys = BTreeMap::new();
    for line in text.lines() {
        let (name, hash) = line.split_once(' ')?;
        if keys.len() >= LIMIT
            || !name_ok(name)
            || hash.len() != 40
            || !hash.bytes().all(|c| c.is_ascii_hexdigit())
            || keys.insert(name.to_owned(), hash.to_owned()).is_some()
        {
            return None;
        }
    }
    Some(keys)
}

fn identical(mut input: File, bytes: &[u8]) -> Option<bool> {
    if input.metadata().ok()?.len() != bytes.len() as u64 {
        return Some(false);
    }
    let mut buf = [0u8; 32 * 1024];
    for chunk in bytes.chunks(buf.len()) {
        input.read_exact(&mut buf[..chunk.len()]).ok()?;
        if &buf[..chunk.len()] != chunk {
            return Some(false);
        }
    }
    Some(true)
}

pub(super) fn selected(c: &CodegenContext, todo: &[ThinModule<Llvm>], copies: usize) {
    if !enabled() {
        return;
    }
    let mut slot = CURRENT.lock().unwrap();
    let Some(audit) = slot.as_mut() else { return };
    audit.copies = copies;
    let previous = c.old_incr_comp_session_dir.as_deref();
    let before = previous.and_then(keys);
    let after = c.new_incr_comp_session_dir.as_deref().and_then(keys);
    for job in todo {
        // The pinned LLVM backend opens restored modules from a file.
        // Only a Local buffer came from a freshly serialized LLVM module.
        if !matches!(job.shared.modules[job.idx], SerializedModule::Local(_)) {
            audit.green += 1;
            continue;
        }
        audit.red += 1;
        let Some(old) = previous else { continue };
        let name = job.name();
        if !audit.previous.contains(name) {
            continue;
        }
        let Some(file) = open(&old.join(format!("{name}.pre-lto.bc"))) else {
            continue;
        };
        if identical(file, job.data()) != Some(true) {
            continue;
        }
        audit.equal += 1;
        let Some(key) = before.as_ref().and_then(|m| m.get(name)) else {
            continue;
        };
        if after.as_ref().and_then(|m| m.get(name)) != Some(key) {
            continue;
        }
        audit.same_key += 1;
        if let Some(object) = open(&old.join(format!("{name}.o"))) {
            audit.objects.insert(name.to_owned(), object);
        }
    }
}

fn compare(mut file: File, mut old: File) -> io::Result<bool> {
    let mut left = file.metadata()?.len();
    if left != old.metadata()?.len() {
        return Ok(false);
    }
    let (mut a, mut b) = ([0u8; 32 * 1024], [0u8; 32 * 1024]);
    while left > 0 {
        let n = left.min(a.len() as u64) as usize;
        file.read_exact(&mut a[..n])?;
        old.read_exact(&mut b[..n])?;
        if a[..n] != b[..n] {
            return Ok(false);
        }
        left -= n as u64;
    }
    Ok(true)
}

pub(super) fn finish(modules: &CompiledModules) {
    if !enabled() {
        return;
    }
    let Some(mut audit) = CURRENT.lock().unwrap().take() else {
        return;
    };
    eprintln!(
        "skyforge: measurements inspected_units={} assembly_units={} unknown_units={}",
        audit.checked_units, audit.assembly, audit.other
    );
    let mut checked = 0;
    let mut same = 0;
    for module in &modules.modules {
        let Some(old) = audit.objects.remove(&module.name) else {
            continue;
        };
        let Some(path) = module.object.as_deref() else {
            continue;
        };
        if let Some(equal) = open(path).and_then(|file| compare(file, old).ok()) {
            checked += 1;
            same += usize::from(equal);
        }
    }
    eprintln!(
        "skyforge: measurements thin_generated={} thin_reoptimized={} thin_restored={} thin_equal={} thin_same_key={} thin_checked={checked} thin_identical={same}",
        audit.red, audit.green, audit.copies, audit.equal, audit.same_key
    );
}
