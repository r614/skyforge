//! Restrict read-only views to immutable, local NTFS archives for the
//! pinned x64 MSVC test experiment. No path or metadata cache.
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
use rustc_data_structures::owned_slice::{try_slice_owned, OwnedSlice};
use rustc_metadata::{
    creader::{MetadataLoader, MetadataLoaderDyn},
    fs::METADATA_FILENAME,
};
use rustc_session::EarlySession;
use rustc_target::spec::Target;
use std::{
    fs::File,
    os::windows::{
        fs::{MetadataExt, OpenOptionsExt},
        io::AsRawHandle,
    },
    path::Path,
    sync::{
        atomic::{AtomicU64, Ordering::Relaxed},
        Arc,
    },
};

#[derive(Default)]
pub struct Policy {
    verify: bool,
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
    let verify = match std::env::var("SKYFORGE_METADATA_VIEW").as_deref() {
        Ok("read") => false,
        Ok("verify") => true,
        _ => return None,
    };
    Some(Arc::new(Policy {
        verify,
        ..Policy::default()
    }))
}

pub fn select(
    policy: &Option<Arc<Policy>>,
    loader: Box<MetadataLoaderDyn>,
) -> Box<MetadataLoaderDyn> {
    match policy {
        Some(p) => Box::new(Reader(p.clone(), loader)),
        None => loader,
    }
}

pub fn report(policy: &Option<Arc<Policy>>) {
    if let Some(p) = policy {
        eprintln!("skyforge: measurements mapped_rlibs={} verified_rlibs={} fallback_rlibs={} archive_bytes={} section_bytes={}",
            p.mapped.load(Relaxed), p.verified.load(Relaxed), p.fallback.load(Relaxed),
            p.archives.load(Relaxed), p.sections.load(Relaxed));
    }
}

struct Reader(Arc<Policy>, Box<MetadataLoaderDyn>);

// Drop the mapping before closing the handle that protects its contents.
struct View {
    map: Mmap,
    _guard: File,
}

#[allow(unsafe_code)]
pub(super) fn local_ntfs(file: &File) -> bool {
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
        return false;
    }
    let disk = path[PREFIX.len()..n]
        .split(|&u| u == b'\\' as u16)
        .next()
        .unwrap_or_default();
    if disk.is_empty() || !disk.iter().all(|d| (48..=57).contains(d)) {
        return false;
    }
    let ok =
        unsafe { GetVolumeInformationByHandleW(handle, None, None, None, None, Some(&mut fs)) };
    ok.is_ok() && fs[..5].iter().copied().eq("NTFS\0".encode_utf16())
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

#[allow(unsafe_code)]
fn guarded(path: &Path) -> Option<(OwnedSlice, usize)> {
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
        || !local_ntfs(&file)
    {
        return None;
    }
    // SAFETY: on local NTFS the read-only open denies existing and new
    // writers, writable file mappings and deletion (also via hard links).
    // All clones of the slice retain this exact file until after unmapping.
    let map = unsafe { MmapOptions::new().map(&file).ok()? };
    let len = map.len();
    let slice = try_slice_owned(View { map, _guard: file }, |v| section(&v.map).ok_or(())).ok()?;
    Some((slice, len))
}

impl MetadataLoader for Reader {
    fn get_rlib_metadata(&self, target: &Target, path: &Path) -> Result<OwnedSlice, String> {
        if target.llvm_target == "x86_64-pc-windows-msvc" && !target.is_like_aix {
            if let Some((slice, len)) = guarded(path) {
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
