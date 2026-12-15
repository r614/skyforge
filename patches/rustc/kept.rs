//! Borrow a bounded set of unchanged LINK inputs. Never pass a persistent
//! name as a CompiledModule output. rustc unlinks those after linking.
use super::{Pending, cleanup};
use rustc_codegen_ssa::{CompiledModules, CrateInfo, NativeLib};
use rustc_middle::middle::dependency_format::Linkage;
use rustc_session::Session;
use rustc_span::Symbol;
use rustc_structures::{CrateType, NativeLibKind};
use std::{
    collections::{BTreeMap, BTreeSet},
    fs::{self, File},
    io,
    os::windows::fs::{MetadataExt, OpenOptionsExt},
    path::{Path, PathBuf},
    sync::atomic::{AtomicU64, Ordering},
};

const READ: u32 = 1;
const WRITE: u32 = 2;
const DELETE: u32 = 4;
const OPEN_REPARSE_POINT: u32 = 0x0020_0000;
const BACKUP_SEMANTICS: u32 = 0x0200_0000;
const REPARSE_POINT: u32 = 0x400;
const MAX_LINKS: u32 = 512;
const MAX_BYTES: u64 = 64 << 20;

/// Each link is charged by full length even if the incremental directory
/// owns the same bytes. A full pool stays usable and new inputs fall back
/// to ordinary temporary links. Only Cargo's target cleanup removes it.
pub struct Pool {
    dir: PathBuf,
    _guard: File,
    existing: BTreeSet<String>,
    // One CAS reserves both a slot and its byte budget.
    remaining: AtomicU64,
}

impl Pool {
    pub fn open(local_ntfs: fn(&File) -> bool) -> Option<Self> {
        let dir = super::current()?.join(".sf-objects-v1");
        if !dir.is_absolute() || dir.to_str().is_none() {
            return None;
        }
        match fs::create_dir(&dir) {
            Ok(()) => (),
            Err(e) if e.kind() == io::ErrorKind::AlreadyExists => (),
            Err(_) => return None,
        }
        let guard = File::options()
            .read(true)
            .share_mode(READ | WRITE)
            .custom_flags(BACKUP_SEMANTICS | OPEN_REPARSE_POINT)
            .open(&dir)
            .ok()?;
        let meta = guard.metadata().ok()?;
        if !meta.is_dir() || meta.file_attributes() & REPARSE_POINT != 0 || !local_ntfs(&guard) {
            return None;
        }
        let mut existing = BTreeSet::new();
        let mut bytes = MAX_BYTES;
        let mut slots = MAX_LINKS;
        for item in fs::read_dir(&dir).ok()? {
            let item = item.ok()?;
            let meta = item.metadata().ok()?;
            let name = item.file_name().into_string().ok()?;
            let stem = name.strip_prefix("-h")?.strip_suffix(".o")?;
            if !meta.is_file()
                || meta.file_attributes() & REPARSE_POINT != 0
                || stem.len() != 64
                || !stem.bytes().all(|b| b.is_ascii_hexdigit())
            {
                return None;
            }
            bytes = bytes.checked_sub(meta.len())?;
            slots = slots.checked_sub(1)?;
            existing.insert(name);
        }
        Some(Self {
            dir,
            _guard: guard,
            existing,
            remaining: AtomicU64::new((u64::from(slots) << 32) | bytes),
        })
    }

    /// Caller holds the original against writes and renames from before
    /// hashing until after this operation. Names alone never establish a hit.
    pub fn pin(&self, original: &File, source: &Path, cgu: &str, digest: &str) -> Option<Input> {
        let leaf = format!("{digest}.o");
        let path = self.dir.join(&leaf);
        let new = !self.existing.contains(&leaf);
        if new {
            let size = original.metadata().ok()?.len();
            self.remaining
                .try_update(Ordering::Relaxed, Ordering::Relaxed, |n| {
                    (n >> 32 != 0 && (n & 0xffff_ffff) >= size).then(|| n - (1 << 32) - size)
                })
                .ok()?;
            // Never open an existing destination for writing or unlink it.
            fs::hard_link(source, &path).ok()?;
        }
        // While rustc collects old session names, allow unlink but exclude
        // writers. Keep this handle alive so file IDs cannot be recycled.
        let mut file = open(&path, READ | DELETE).ok()?;
        let compared = cleanup::identity(&file)? != cleanup::identity(original)?;
        if compared {
            // A rebuilt incremental directory can have identical native
            // objects under new file IDs. Rehash the actual guarded bytes.
            let size = original.metadata().ok()?.len();
            if new
                || file.metadata().ok()?.len() != size
                || super::hash_bytes(&mut file, size, cgu, "o")
                    .ok()?
                    .to_hex()
                    .as_str()
                    != digest.strip_prefix("-h")?
            {
                return None;
            }
        }
        Some(Input {
            path,
            file,
            new,
            compared,
        })
    }
}

fn open(path: &Path, share: u32) -> io::Result<File> {
    File::options()
        .read(true)
        .share_mode(share)
        .custom_flags(OPEN_REPARSE_POINT)
        .open(path)
}

pub struct Input {
    path: PathBuf,
    file: File,
    pub new: bool,
    pub compared: bool,
}

impl Input {
    fn check(&self) -> Option<File> {
        // Now also exclude deletion and rename until LINK has exited.
        let final_guard = open(&self.path, READ).ok()?;
        if cleanup::identity(&final_guard)? != cleanup::identity(&self.file)? {
            return None;
        }
        Some(final_guard)
    }
}

#[derive(Default)]
pub struct Inputs {
    pub pool: Option<Pool>,
    pub modules: BTreeMap<String, Input>,
}

impl Inputs {
    /// The build checks the exact SSA link, allocator and argument emitters.
    /// For an MSVC executable there is no metadata object or as-needed
    /// option between the local objects and local libraries. add_object
    /// and a verbatim LinkArg both append one raw argument. Move that
    /// ordered list as a unit so only temporary names can be cleaned up.
    pub fn prepare(
        &self,
        sess: &Session,
        modules: &mut CompiledModules,
        info: &mut CrateInfo,
        pending: &mut Pending,
    ) -> Vec<File> {
        let guards = self.arguments(sess, modules, info).unwrap_or_else(|| {
            sess.dcx()
                .fatal("could not verify retained MSVC linker inputs")
        });
        pending.clean_after_link();
        guards
    }

    fn arguments(
        &self,
        sess: &Session,
        modules: &mut CompiledModules,
        info: &mut CrateInfo,
    ) -> Option<Vec<File>> {
        if self.pool.is_none()
            || !sess.opts.unstable_opts.link_native_libraries
            || !sess.target.is_like_msvc
            || info.crate_types != [CrateType::Executable]
        {
            return None;
        }
        let use_allocator = !info.dependency_formats[&CrateType::Executable]
            .iter()
            .any(|&l| l == Linkage::Dynamic);
        let mut prefix = Vec::new();
        let mut names = BTreeSet::new();
        let mut push = |path: &Path| -> Option<()> {
            // The native library loop elides adjacent identical arguments.
            // Do not allow any of our names to participate in that.
            if !path.is_absolute() || !names.insert(path.to_path_buf()) {
                return None;
            }
            let name = Symbol::intern(path.to_str()?);
            prefix.push(NativeLib {
                kind: NativeLibKind::LinkArg,
                name,
                cfg: None,
                verbatim: true,
                dll_imports: Vec::new(),
            });
            Some(())
        };
        let mut guards = Vec::with_capacity(self.modules.len());
        for m in &mut modules.modules {
            if let Some(pin) = self.modules.get(&m.name) {
                if m.object.is_some() || m.global_asm_object.is_some() {
                    return None;
                }
                guards.push(pin.check()?);
                rustc_session::output::check_file_is_writeable(&pin.path, sess);
                push(&pin.path)?;
            } else {
                for path in m
                    .object
                    .take()
                    .into_iter()
                    .chain(m.global_asm_object.take())
                {
                    rustc_session::output::check_file_is_writeable(&path, sess);
                    push(&path)?;
                }
            }
        }
        if guards.len() != self.modules.len() {
            return None;
        }
        if use_allocator && let Some(allocator) = &mut modules.allocator_module {
            for path in allocator
                .object
                .take()
                .into_iter()
                .chain(allocator.global_asm_object.take())
            {
                push(&path)?;
            }
        }
        let last = prefix.last()?.name;
        if info.used_libraries.iter().any(|lib| lib.name == last) {
            return None;
        }
        prefix.append(&mut info.used_libraries);
        info.used_libraries = prefix;
        Some(guards)
    }
}
