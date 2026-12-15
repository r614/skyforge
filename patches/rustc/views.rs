//! Restrict read-only views to immutable, local NTFS archives for the
//! pinned x64 MSVC test experiment. Optionally share a still-live mapping
//! within one compilation after opening and checking the requested file.
extern crate memmap2;
extern crate object;
extern crate windows;

use self::memmap2::{Mmap, MmapOptions};
use self::object::{read::archive::ArchiveFile, Object, ObjectSection};
use self::windows::Win32::{
    Foundation::HANDLE,
    Storage::FileSystem::{
        GetFinalPathNameByHandleW, GetVolumeInformationByHandleW, FILE_ATTRIBUTE_REPARSE_POINT,
        FILE_FLAG_OPEN_REPARSE_POINT, FILE_SHARE_READ, VOLUME_NAME_NT,
    },
};
use rustc_data_structures::{
    marker::IntoDynSyncSend,
    owned_slice::{slice_owned, try_slice_owned, OwnedSlice},
};
use rustc_metadata::{
    creader::{MetadataLoader, MetadataLoaderDyn},
    fs::METADATA_FILENAME,
};
use rustc_session::EarlySession;
use rustc_target::spec::Target;
use std::{
    collections::BTreeMap,
    fs::{File, Metadata},
    ops::Range,
    os::windows::{
        fs::{MetadataExt, OpenOptionsExt},
        io::AsRawHandle,
    },
    path::Path,
    sync::{
        atomic::{AtomicU64, Ordering::Relaxed},
        Arc, Mutex, Weak,
    },
};

// NT device number, NTFS volume serial and file index. A serial by itself
// does not distinguish two volumes cloned from the same disk image.
type Identity = (u32, u32, u64);
const MAX_VIEWS: usize = 1024;

#[derive(Default)]
pub struct Policy {
    verify: bool,
    reuse: bool,
    live: Mutex<BTreeMap<Identity, Weak<Shared>>>,
    hits: AtomicU64,
    misses: AtomicU64,
    hit_bytes: AtomicU64,
    mapped: AtomicU64,
    verified: AtomicU64,
    fallback: AtomicU64,
    archives: AtomicU64,
    sections: AtomicU64,
}

pub fn policy(sess: &EarlySession, backend: &str) -> Option<Arc<Policy>> {
    if !sess.opts.test || backend != "llvm" || sess.target.llvm_target != "x86_64-pc-windows-msvc" {
        return None;
    }
    let (verify, reuse) = match std::env::var("SKYFORGE_METADATA_VIEW").as_deref() {
        Ok("read") => (false, false),
        Ok("verify") => (true, false),
        Ok("reuse") => (false, true),
        Ok("check-reuse") => (true, true),
        _ => return None,
    };
    Some(Arc::new(Policy {
        verify,
        reuse,
        ..Policy::default()
    }))
}

pub fn select(
    policy: &Option<Arc<Policy>>,
    loader: Box<MetadataLoaderDyn>,
) -> Box<MetadataLoaderDyn> {
    match policy {
        Some(p) => Box::new(Reader(IntoDynSyncSend(p.clone()), loader)),
        None => loader,
    }
}

pub fn report(policy: &Option<Arc<Policy>>) {
    if let Some(p) = policy {
        if std::env::var_os("SKYFORGE_TRACE").is_none()
            && std::env::var_os("SKYFORGE_SESSION_TRACE").is_none()
        {
            return;
        }
        eprintln!("skyforge: measurements mapped_rlibs={} verified_rlibs={} fallback_rlibs={} archive_bytes={} section_bytes={}",
            p.mapped.load(Relaxed), p.verified.load(Relaxed), p.fallback.load(Relaxed),
            p.archives.load(Relaxed), p.sections.load(Relaxed));
        if p.reuse {
            eprintln!(
                "skyforge: measurements view_hits={} view_misses={} view_hit_bytes={}",
                p.hits.load(Relaxed),
                p.misses.load(Relaxed),
                p.hit_bytes.load(Relaxed)
            );
        }
    }
}

struct Reader(IntoDynSyncSend<Arc<Policy>>, Box<MetadataLoaderDyn>);

// Drop the mapping before closing the handle that protects its contents.
struct View {
    map: Mmap,
    _guard: File,
}

pub(super) fn local_ntfs(file: &File) -> bool {
    ntfs_device(file, false).is_some()
}

#[allow(unsafe_code)]
fn ntfs_device(file: &File, require_default_stream: bool) -> Option<u32> {
    let handle = HANDLE(file.as_raw_handle());
    let mut path = [0; 1024];
    let mut fs = [0; 32];
    // SAFETY: both bounded buffers and the handle live through these
    // synchronous queries. Inspect the resolved handle, not a path prefix.
    const PREFIX: &str = r"\Device\HarddiskVolume";
    let n = unsafe { GetFinalPathNameByHandleW(handle, &mut path, VOLUME_NAME_NT) } as usize;
    if n <= PREFIX.len()
        || n >= path.len()
        || !path[..PREFIX.len()]
            .iter()
            .copied()
            .eq(PREFIX.encode_utf16())
    {
        return None;
    }
    // Different NTFS data streams can have the same file ID.
    if require_default_stream && path[PREFIX.len()..n].contains(&u16::from(b':')) {
        return None;
    }
    let disk = path[PREFIX.len()..n]
        .split(|&u| u == b'\\' as u16)
        .next()
        .unwrap_or_default();
    if disk.is_empty() {
        return None;
    }
    let number = disk.iter().try_fold(0u32, |n, &d| {
        let digit = d.checked_sub(u16::from(b'0'))?;
        (digit < 10).then_some(())?;
        n.checked_mul(10)?.checked_add(u32::from(digit))
    })?;
    let ok =
        unsafe { GetVolumeInformationByHandleW(handle, None, None, None, None, Some(&mut fs)) };
    (ok.is_ok() && fs[..5].iter().copied().eq("NTFS\0".encode_utf16())).then_some(number)
}

// Same member and section selection as the pinned DefaultMetadataLoader.
// Delegate non-object metadata, unknown formats, and errors to rustc.
fn section(data: &[u8]) -> Option<&[u8]> {
    for member in ArchiveFile::parse(data).ok()?.members() {
        let member = member.ok()?;
        if member.name() == METADATA_FILENAME.as_bytes() {
            return object::File::parse(member.data(data).ok()?)
                .ok()?
                .section_by_name(".rmeta")?
                .data()
                .ok();
        }
    }
    None
}

fn open(path: &Path) -> Option<(File, Metadata)> {
    let file = File::options()
        .read(true)
        .share_mode(FILE_SHARE_READ.0)
        .custom_flags(FILE_FLAG_OPEN_REPARSE_POINT.0)
        .open(path)
        .ok()?;
    let meta = file.metadata().ok()?;
    if !meta.is_file()
        || meta.file_attributes() & FILE_ATTRIBUTE_REPARSE_POINT.0 != 0
        || meta.len() == 0
    {
        return None;
    }
    Some((file, meta))
}

#[allow(unsafe_code)]
fn map_guarded(file: File) -> Option<View> {
    // SAFETY: on local NTFS the read-only open denies existing and new
    // writers, writable file mappings and deletion (also via hard links).
    // All clones of the slice retain this exact file until after unmapping.
    let map = unsafe { MmapOptions::new().map(&file).ok()? };
    Some(View { map, _guard: file })
}

fn guarded(path: &Path) -> Option<(OwnedSlice, usize)> {
    let (file, _) = open(path)?;
    if !local_ntfs(&file) {
        return None;
    }
    let view = map_guarded(file)?;
    let len = view.map.len();
    let slice = try_slice_owned(view, |v| section(&v.map).ok_or(())).ok()?;
    Some((slice, len))
}

struct Shared {
    view: View,
    section: Range<usize>,
}

impl Shared {
    fn slice(self: Arc<Self>) -> (OwnedSlice, usize) {
        let len = self.view.map.len();
        (slice_owned(self, |v| &v.view.map[v.section.clone()]), len)
    }
}

fn reused(path: &Path, policy: &Policy) -> Option<(OwnedSlice, usize)> {
    let (file, meta) = open(path)?;
    if path.file_name()?.as_encoded_bytes().contains(&b':') {
        return None;
    }
    let key = (
        ntfs_device(&file, true)?,
        meta.volume_serial_number()?,
        meta.file_index()?,
    );
    // No file I/O while holding the index. On contention just make a view.
    // If the original handle closed, its weak reference cannot upgrade,
    // even if NTFS has since recycled the file ID.
    let hit = policy
        .live
        .try_lock()
        .ok()
        .and_then(|m| m.get(&key)?.upgrade());
    if let Some(shared) = hit {
        if shared.view.map.len() as u64 != meta.len() {
            return None;
        }
        policy.hits.fetch_add(1, Relaxed);
        policy.hit_bytes.fetch_add(meta.len(), Relaxed);
        return Some(shared.slice());
    }

    let view = map_guarded(file)?;
    let bytes = section(&view.map)?;
    let start = bytes
        .as_ptr()
        .addr()
        .checked_sub(view.map.as_ptr().addr())?;
    let range = start..start.checked_add(bytes.len())?;
    view.map.get(range.clone())?;
    let shared = Arc::new(Shared {
        view,
        section: range,
    });
    if let Ok(mut index) = policy.live.try_lock() {
        if index.len() < MAX_VIEWS || index.contains_key(&key) {
            index.insert(key, Arc::downgrade(&shared));
        }
    }
    policy.misses.fetch_add(1, Relaxed);
    Some(shared.slice())
}

impl MetadataLoader for Reader {
    fn get_rlib_metadata(&self, target: &Target, path: &Path) -> Result<OwnedSlice, String> {
        if target.llvm_target == "x86_64-pc-windows-msvc" && !target.is_like_aix {
            let input = if self.0.reuse {
                reused(path, &self.0)
            } else {
                guarded(path)
            };
            if let Some((slice, len)) = input {
                if self.0.verify {
                    let stock = self.1.get_rlib_metadata(target, path)?;
                    if *stock != *slice {
                        return Err(format!("metadata mismatch in '{}'", path.display()));
                    }
                    self.0.verified.fetch_add(1, Relaxed);
                }
                self.0.mapped.fetch_add(1, Relaxed);
                self.0.archives.fetch_add(len as u64, Relaxed);
                self.0.sections.fetch_add(slice.len() as u64, Relaxed);
                return Ok(slice);
            }
        }
        self.0.fallback.fetch_add(1, Relaxed);
        self.1.get_rlib_metadata(target, path)
    }

    fn get_dylib_metadata(&self, target: &Target, path: &Path) -> Result<OwnedSlice, String> {
        self.1.get_dylib_metadata(target, path)
    }
}
