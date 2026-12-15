// Guard the actual handles for the lifetime of a read-only local NTFS mapping.
// Included by isolated incremental and standalone metadata readers.
extern crate memmap2;
extern crate windows;

use self::windows::Win32::{
    Foundation::HANDLE,
    Storage::FileSystem::{
        FILE_ATTRIBUTE_REPARSE_POINT, FILE_FLAG_BACKUP_SEMANTICS, FILE_FLAG_OPEN_REPARSE_POINT,
        FILE_SHARE_READ, FILE_SHARE_WRITE, GetFinalPathNameByHandleW,
        GetVolumeInformationByHandleW, VOLUME_NAME_NT,
    },
    System::{
        ProcessStatus::{K32GetProcessMemoryInfo, PROCESS_MEMORY_COUNTERS_EX},
        Threading::GetCurrentProcess,
    },
};
use rustc_data_structures::memmap::Mmap;
use std::{
    fs::File,
    os::windows::{
        fs::{MetadataExt, OpenOptionsExt},
        io::AsRawHandle,
    },
    path::Path,
};

// Keep the fields private and in this order. Unmap before releasing
// either guard, including when header checking or decoding fails.
pub(super) struct View<D = File> {
    data: memmap2::Mmap,
    _file: File,
    _directory: D,
}

fn resolved<'a>(file: &File, buf: &'a mut [u16]) -> Option<&'a [u16]> {
    // SAFETY: the handle and bounded UTF-16 buffer live through the call.
    let len =
        unsafe { GetFinalPathNameByHandleW(HANDLE(file.as_raw_handle()), buf, VOLUME_NAME_NT) }
            as usize;
    (len != 0 && len < buf.len()).then(|| &buf[..len])
}

fn local_file(directory: &File, file: &File, leaf: &str) -> Option<()> {
    // Inspect the handles already open. Even if another path component
    // moves, the decoder and verifier never open this filename again.
    let mut dir = [0; 1024];
    let mut path = [0; 1024];
    let parent = resolved(directory, &mut dir)?;
    let name = resolved(file, &mut path)?.strip_prefix(parent)?;
    let expected = std::iter::once(u16::from(b'\\')).chain(leaf.encode_utf16());
    if !name.iter().copied().eq(expected) {
        return None;
    }
    const PREFIX: &str = r"\Device\HarddiskVolume";
    if !parent
        .get(..PREFIX.len())?
        .iter()
        .copied()
        .eq(PREFIX.encode_utf16())
        || parent.contains(&u16::from(b':'))
    {
        return None;
    }
    let disk = parent[PREFIX.len()..]
        .split(|&u| u == u16::from(b'\\'))
        .next()?;
    if disk.is_empty() || !disk.iter().all(|u| (48..=57).contains(u)) {
        return None;
    }
    let mut fs = [0; 32];
    // SAFETY: the handle remains open and the API receives a bounded slice.
    unsafe {
        GetVolumeInformationByHandleW(
            HANDLE(file.as_raw_handle()),
            None,
            None,
            None,
            None,
            Some(&mut fs),
        )
    }
    .ok()?;
    fs[..5]
        .iter()
        .copied()
        .eq("NTFS\0".encode_utf16())
        .then_some(())
}

fn pin_parent(path: &Path) -> Option<File> {
    // Pin the final directory against rename and reject redirections.
    let directory = File::options()
        .read(true)
        .share_mode(FILE_SHARE_READ.0 | FILE_SHARE_WRITE.0)
        .custom_flags(FILE_FLAG_BACKUP_SEMANTICS.0 | FILE_FLAG_OPEN_REPARSE_POINT.0)
        .open(path.parent()?)
        .ok()?;
    let dir = directory.metadata().ok()?;
    if !dir.is_dir() || dir.file_attributes() & FILE_ATTRIBUTE_REPARSE_POINT.0 != 0 {
        return None;
    }
    Some(directory)
}

fn guarded<D: std::borrow::Borrow<File>>(
    path: &Path,
    verify: bool,
    leaf: &str,
    share: u32,
    directory: D,
) -> Option<View<D>> {
    if share & FILE_SHARE_WRITE.0 != 0 {
        return None;
    }
    let file = File::options()
        .read(true)
        .share_mode(share)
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
    local_file(directory.borrow(), &file, leaf)?;
    // SAFETY: on local NTFS, exclude writers and writable mappings through
    // every name. Both mappings use the same open file. A permitted unlink
    // cannot change the bytes in an existing mapping of that file object.
    let data = unsafe { memmap2::MmapOptions::new().map(&file) }.ok()?;
    if verify {
        // SAFETY: the original guarded handle outlives the stock view.
        let stock = unsafe { Mmap::map(file.try_clone().ok()?) }.ok()?;
        assert!(&data[..] == &stock[..], "read-only mapping mismatch");
    }
    Some(View {
        data,
        _file: file,
        _directory: directory,
    })
}

// Capture private commitment at the same points on both paths, only when tracing.
fn private() -> usize {
    let mut mem = PROCESS_MEMORY_COUNTERS_EX::default();
    let size = size_of_val(&mem) as u32;
    mem.cb = size;
    // SAFETY: the extended process counters have the required prefix,
    // alignment and byte count and stay live for this synchronous query.
    if unsafe { K32GetProcessMemoryInfo(GetCurrentProcess(), (&raw mut mem).cast(), size) }
        .as_bool()
    {
        mem.PrivateUsage
    } else {
        0
    }
}
