//! Borrow a bounded set of unchanged LINK inputs. Never pass a persistent
//! name as a CompiledModule output. rustc unlinks those after linking.
use super::{Native, Pending, blake3, cleanup, journal};
use crate::phases;
use rustc_codegen_ssa::{CompiledModules, CrateInfo, NativeLib};
use rustc_middle::middle::dependency_format::Linkage;
use rustc_session::Session;
use rustc_span::Symbol;
use rustc_structures::{CrateType, NativeLibKind};
use std::{
    collections::{BTreeMap, BTreeSet},
    fs::{self, File},
    io::{self, Seek},
    os::windows::{
        ffi::OsStrExt,
        fs::{MetadataExt, OpenOptionsExt},
    },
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

/// Reference a compiler-selected object while waiting for the final
/// partition. Its actual LINK name can depend on all the work products.
pub struct Source {
    path: PathBuf,
    pub(super) input: Native,
}

impl Source {
    pub fn read(path: &Path, name: &str) -> io::Result<Self> {
        Ok(Self {
            path: path.to_owned(),
            input: super::native_hash(path, name, "o")?,
        })
    }

    pub(super) fn refresh(mut self, target: &Path) -> io::Result<()> {
        self.input.file.rewind()?;
        let mut fresh = File::create_new(target)?;
        let len = self.input.meta.len();
        if io::copy(&mut self.input.file, &mut fresh)? != len {
            return Err(io::Error::other("incomplete private linker input"));
        }
        phases::object(phases::Object::Copy(len));
        Ok(())
    }
}

/// Charge every name at full length, even if the incremental directory
/// owns the same bytes. The persistent content pool and session-owned
/// journal slots never occupy the same directory.
pub struct Pool {
    dir: PathBuf,
    _guard: File,
    session: Option<rustc_data_structures::flock::Lock>,
    existing: BTreeSet<String>,
    slots: bool,
    // One CAS reserves both a slot and its byte budget.
    remaining: AtomicU64,
}

impl Pool {
    /// Borrow directly from rustc's chosen session. The existing compiler
    /// reader lock protects the handoff to this second shared lock. It
    /// remains held until the backend (including LINK) has finished.
    pub fn borrow(old: &Path, local_ntfs: fn(&File) -> bool) -> Option<Self> {
        if !old.is_absolute() || old.to_str().is_none() || super::current().is_some() {
            return None;
        }
        let guard = File::options()
            .read(true)
            .share_mode(READ | WRITE)
            .custom_flags(BACKUP_SEMANTICS | OPEN_REPARSE_POINT)
            .open(old)
            .ok()?;
        let meta = guard.metadata().ok()?;
        if !meta.is_dir() || meta.file_attributes() & REPARSE_POINT != 0 || !local_ntfs(&guard) {
            return None;
        }
        Some(Self {
            dir: old.to_owned(),
            session: Some(rustc_incremental::pin_for_link(old).ok()?),
            _guard: guard,
            existing: BTreeSet::new(),
            slots: false,
            remaining: AtomicU64::new(0),
        })
    }

    pub fn borrowed(&self) -> bool {
        self.session.is_some()
    }

    pub fn selected(&self, source: &Path) -> Option<Input> {
        if !self.borrowed()
            || source.parent()? != self.dir
            || source.as_os_str().encode_wide().count() >= 260
        {
            return None;
        }
        // Deny writes and pin the ID now. The compiler can still create
        // the next incremental name. Input::check reopens and denies delete
        // at LINK entry and refuses a replacement, even at the same path.
        let file = open(source, READ | DELETE).ok()?;
        let meta = file.metadata().ok()?;
        if meta.permissions().readonly() {
            return None;
        }
        Some(Input {
            path: source.to_owned(),
            id: cleanup::identity_of(&meta)?,
            _guard: file,
            modified: meta.modified().ok(),
            new: false,
            compared: false,
        })
    }

    pub fn open(local_ntfs: fn(&File) -> bool, slots: bool) -> Option<Self> {
        let out = super::current()?;
        if !out.is_absolute() || out.to_str().is_none() {
            return None;
        }
        let (dir, guard) = if slots {
            let (dir, guard) = journal::receipt::slots()?;
            let target = File::options()
                .read(true)
                .custom_flags(BACKUP_SEMANTICS | OPEN_REPARSE_POINT)
                .open(&out)
                .ok()?;
            let target = target.metadata().ok()?;
            if !target.is_dir()
                || target.file_attributes() & REPARSE_POINT != 0
                || guard.metadata().ok()?.volume_serial_number()?
                    != target.volume_serial_number()?
            {
                return None;
            }
            (dir, guard)
        } else {
            let dir = out.join(".sf-objects-v1");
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
            (dir, guard)
        };
        if !dir.is_absolute() || dir.to_str().is_none() {
            return None;
        }
        // LINK need not be long-path aware even if the compiler is.
        // Leave room for the separator, -h, 64 hexadecimal digits and .o.
        if dir.as_os_str().encode_wide().count() + 1 + 68 >= 260 {
            return None;
        }
        let meta = guard.metadata().ok()?;
        if !meta.is_dir() || meta.file_attributes() & REPARSE_POINT != 0 || !local_ntfs(&guard) {
            return None;
        }
        let mut existing = BTreeSet::new();
        let mut bytes = MAX_BYTES;
        let mut available = MAX_LINKS;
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
            available = available.checked_sub(1)?;
            existing.insert(name);
        }
        Some(Self {
            dir,
            _guard: guard,
            session: None,
            existing,
            slots,
            remaining: AtomicU64::new((u64::from(available) << 32) | bytes),
        })
    }

    /// Caller holds the original against writes and renames from before
    /// hashing until after this operation. Names alone never establish a hit.
    pub fn pin(&self, original: &Native, source: &Path, cgu: &str, digest: &str) -> Option<Input> {
        assert!(!self.slots);
        self.link(original, source, cgu, format!("{digest}.o"))
    }

    fn reserve(&self, size: u64) -> Option<()> {
        self.remaining
            .try_update(Ordering::Relaxed, Ordering::Relaxed, |n| {
                (n >> 32 != 0 && (n & 0xffff_ffff) >= size).then(|| n - (1 << 32) - size)
            })
            .ok()
            .map(|_| ())
    }

    fn link(&self, original: &Native, source: &Path, cgu: &str, leaf: String) -> Option<Input> {
        let path = self.dir.join(&leaf);
        let new = !self.existing.contains(&leaf);
        let size = original.meta.len();
        if new {
            self.reserve(size)?;
            // Never open an existing destination for writing or unlink it.
            phases::timed("alias_link", || fs::hard_link(source, &path)).ok()?;
            phases::object(phases::Object::Alias);
        }
        // While rustc collects old session names, allow unlink but exclude
        // writers. Keep this handle alive so file IDs cannot be recycled.
        let mut file = phases::timed("alias_open", || open(&path, READ | DELETE)).ok()?;
        let meta = file.metadata().ok()?;
        if meta.permissions().readonly() || meta.len() != size {
            return None;
        }
        let id = cleanup::identity_of(&meta)?;
        let compared = id != cleanup::identity_of(&original.meta)?;
        if compared {
            // A rebuilt incremental directory can have identical native
            // objects under new file IDs. Rehash the actual guarded bytes.
            if new || super::hash_bytes(&mut file, size, cgu, "o").ok()? != original.hash {
                return None;
            }
        }
        Some(Input {
            path,
            _guard: file,
            id,
            modified: meta.modified().ok(),
            new,
            compared,
        })
    }

    // Hash the normalized final filename, including the journal nonce.
    // Two link sessions cannot authorize one another's slot names.
    fn leaf(path: &Path) -> Option<String> {
        let key = blake3::Hash::from_bytes(journal::key(path)?);
        Some(format!("-h{}.o", key.to_hex()))
    }

    pub(super) fn cached(
        &self,
        source: &Source,
        name: &str,
        logical: &Path,
    ) -> Option<(Input, std::time::SystemTime)> {
        assert!(self.slots);
        let meta = &source.input.meta;
        if meta.permissions().readonly() || !super::precise(meta.modified().ok()?) {
            return None;
        }
        let pin = self.link(&source.input, &source.path, name, Self::leaf(logical)?)?;
        let time = pin.modified?;
        // A byte-identical alias can have a different file ID and
        // timestamp. Keep future times out of the journal watermark.
        super::precise(time).then_some((pin, time))
    }

    // A name carrying different bytes needs a newly written input on
    // *every* subsequent use. Remove only a verified alias in our own
    // temporary directory. Never truncate or retimestamp a hardlink.
    fn temporary(&self, path: &Path, pending: &mut Pending) -> Option<(PathBuf, File)> {
        assert!(self.slots);
        let leaf = Self::leaf(path)?;
        let dest = self.dir.join(&leaf);
        let source = open(path, READ).ok()?;
        let expected = cleanup::identity(&source)?;
        if self.existing.contains(&leaf) {
            let previous = open(&dest, READ | DELETE).ok()?;
            if cleanup::identity(&previous)? == expected {
                let guard = open(&dest, READ).ok()?;
                if cleanup::identity(&guard)? != expected {
                    return None;
                }
                return Some((dest, guard));
            }
            // Keep the old charge until the end of the link.
            if !Pending::retire(&dest, previous) {
                return None;
            }
        }
        self.reserve(source.metadata().ok()?.len())?;
        fs::hard_link(path, &dest).ok()?;
        phases::object(phases::Object::Alias);
        let guard = open(&dest, READ).ok()?;
        if cleanup::identity(&guard)? != expected {
            return None;
        }
        pending.track(&dest);
        Some((dest, guard))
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
    // Keep this handle open until after the final path identity check.
    _guard: File,
    id: (u32, u64),
    modified: Option<std::time::SystemTime>,
    pub new: bool,
    pub compared: bool,
}

impl Input {
    /// Only a content match under a different file ID needs a second
    /// hash on the next build. Our handle prevents reuse of this ID.
    pub fn duplicate(&self) -> Option<(&Path, (u32, u64))> {
        self.compared.then_some((&self.path, self.id))
    }

    fn check(&self, sess: &Session) -> Option<File> {
        // Now also exclude deletion and rename until LINK has exited.
        let final_guard = open(&self.path, READ).ok()?;
        let meta = final_guard.metadata().ok()?;
        if cleanup::identity_of(&meta)? != self.id {
            return None;
        }
        // This is the very file the linker will read. Reuse its attributes
        // on the writable path and leave diagnostics to rustc.
        if meta.permissions().readonly() {
            rustc_session::output::check_file_is_writeable(&self.path, sess);
        }
        Some(final_guard)
    }
}

#[derive(Default)]
pub struct Inputs {
    pub pool: Option<Pool>,
    pub modules: BTreeMap<String, Input>,
    pub(super) project: BTreeSet<PathBuf>,
}

impl Inputs {
    pub fn active(&self) -> bool {
        !self.modules.is_empty() || !self.project.is_empty()
    }

    pub(super) fn slots(&self) -> bool {
        self.pool.as_ref().is_some_and(|p| p.slots)
    }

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
        let guards = self
            .arguments(sess, modules, info, pending)
            .unwrap_or_else(|| {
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
        pending: &mut Pending,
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
        let borrowed = self.pool.as_ref()?.borrowed();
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
        let mut projected = 0;
        for m in &mut modules.modules {
            if let Some(pin) = self.modules.get(&m.name) {
                if m.object.is_some() || m.global_asm_object.is_some() {
                    return None;
                }
                guards.push(phases::timed("link_check", || pin.check(sess))?);
                push(&pin.path)?;
            } else {
                for path in m
                    .object
                    .take()
                    .into_iter()
                    .chain(m.global_asm_object.take())
                {
                    rustc_session::output::check_file_is_writeable(&path, sess);
                    if borrowed {
                        pending.track(&path);
                    }
                    if self.project.contains(&path) {
                        if let Some((dest, guard)) = self.pool.as_ref()?.temporary(&path, pending) {
                            guards.push(guard);
                            projected += 1;
                            push(&dest)?;
                            continue;
                        }
                    }
                    push(&path)?;
                }
            }
        }
        if guards.len() != self.modules.len() + projected {
            return None;
        }
        if use_allocator && let Some(allocator) = &mut modules.allocator_module {
            for path in allocator
                .object
                .take()
                .into_iter()
                .chain(allocator.global_asm_object.take())
            {
                if borrowed {
                    pending.track(&path);
                }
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
