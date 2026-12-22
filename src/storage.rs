//! On-demand file accounting. A scan racing rustc's cleanup is approximate.
//! Allocation excludes directory overhead and can double-count shared extents.
use std::{
    collections::{HashMap, HashSet},
    ffi::OsStr,
    fs, io,
    path::Path,
};

// Non-blocking lifetime guards for host markers and immutable compiler
// baselines. Use the same operation on both sides of each protocol.
#[cfg(any(target_os = "linux", target_os = "macos"))]
#[allow(unsafe_code)]
pub(crate) fn try_lock(file: &fs::File, exclusive: bool) -> io::Result<()> {
    use std::os::fd::AsRawFd;
    unsafe extern "C" {
        fn flock(fd: i32, operation: i32) -> i32;
    }
    const LOCK_SH: i32 = 1;
    const LOCK_EX: i32 = 2;
    const LOCK_NB: i32 = 4;
    let operation = LOCK_NB | if exclusive { LOCK_EX } else { LOCK_SH };
    // SAFETY: the descriptor is borrowed for this call. The kernel drops
    // the lock on last close, including an abrupt process exit.
    if unsafe { flock(file.as_raw_fd(), operation) } == 0 {
        Ok(())
    } else {
        Err(io::Error::last_os_error())
    }
}

#[derive(Default, Debug)]
pub struct Usage {
    pub histories: u64,
    pub sessions: u64,
    pub bitcode: u64,
    pub unique_bitcode: u64,
    pub latest_bitcode: u64,
    pub baseline_bitcode_links: u64,
    pub objects: u64,
    pub unique_objects: u64,
    pub latest_objects: u64,
    pub baseline_links: u64,
    /// File lengths summed over all paths.
    pub logical: u64,
    /// File lengths and filesystem allocation counted once per file identity.
    pub unique: u64,
    pub allocated: u64,
}

pub fn measure(path: &Path) -> io::Result<Usage> {
    let mut usage = Usage::default();
    let mut files = HashMap::new();
    let mut baseline = HashSet::new();
    let mut sessions = HashMap::<_, Vec<_>>::new();
    let mut latest = HashMap::new();
    let mut pending = vec![path.to_owned()];
    while let Some(path) = pending.pop() {
        // Finalized sessions can disappear between enumeration and inspection.
        let meta = match fs::symlink_metadata(&path) {
            Err(e) if e.kind() == io::ErrorKind::NotFound => continue,
            result => result?,
        };
        #[cfg(windows)]
        {
            use std::os::windows::fs::MetadataExt;
            // Skip all reparse points, including directory junctions.
            if meta.file_attributes() & 0x400 != 0 {
                continue;
            }
        }
        let name = path.file_name().unwrap_or_default();
        if meta.is_dir() {
            let name = name.to_string_lossy();
            if name.ends_with("-working") {
                continue;
            }
            usage.histories += u64::from(name.starts_with("unit-"));
            let entries = match fs::read_dir(&path) {
                Err(e) if e.kind() == io::ErrorKind::NotFound => continue,
                result => result?,
            };
            for entry in entries {
                pending.push(entry?.path());
            }
        } else if meta.is_file() {
            let (id, length, allocated) = match info(&path, &meta) {
                Err(e) if e.kind() == io::ErrorKind::NotFound => continue,
                result => result?,
            };
            let extension = path.extension().and_then(OsStr::to_str);
            let object = matches!(extension, Some("o" | "obj"));
            let bitcode = extension == Some("bc");
            usage.sessions += u64::from(name == "dep-graph.bin");
            usage.bitcode += u64::from(bitcode);
            usage.objects += u64::from(object);
            usage.logical += length;
            // Count surviving baseline links in the newest finalized session
            // only. A fork may still contain an older, unmodified seed.
            if let Some(session) = path.parent() {
                if let Some(lineage) = session.ancestors().nth(2).and_then(Path::file_name) {
                    if lineage.to_string_lossy().starts_with("base-") && (object || bitcode) {
                        baseline.insert((id, bitcode));
                    } else if lineage.to_string_lossy().starts_with("tree-") {
                        if name == "dep-graph.bin" {
                            let selected = latest
                                .entry(session.parent().unwrap().to_owned())
                                .or_insert_with(|| session.to_owned());
                            if session > selected.as_path() {
                                *selected = session.to_owned();
                            }
                        }
                        if object || bitcode {
                            sessions
                                .entry(session.to_owned())
                                .or_default()
                                .push((id, bitcode));
                        }
                    }
                }
            }
            // Aliases can have different extensions. Count each identity once
            // per kind and its bytes only once, independent of traversal order.
            let (seen_object, seen_bitcode) = files.entry(id).or_insert_with(|| {
                usage.unique += length;
                usage.allocated += allocated;
                (false, false)
            });
            if object && !*seen_object {
                usage.unique_objects += 1;
                *seen_object = true;
            }
            if bitcode && !*seen_bitcode {
                usage.unique_bitcode += 1;
                *seen_bitcode = true;
            }
        }
    }
    for path in latest.values() {
        if let Some(products) = sessions.get(path) {
            for entry in products {
                let linked = u64::from(baseline.contains(entry));
                if entry.1 {
                    usage.latest_bitcode += 1;
                    usage.baseline_bitcode_links += linked;
                } else {
                    usage.latest_objects += 1;
                    usage.baseline_links += linked;
                }
            }
        }
    }
    Ok(usage)
}

#[cfg(unix)]
fn info(_: &Path, m: &fs::Metadata) -> io::Result<((u64, u64), u64, u64)> {
    use std::os::unix::fs::MetadataExt;
    Ok(((m.dev(), m.ino()), m.len(), m.blocks() * 512))
}

#[cfg(windows)]
#[derive(Clone, Copy, Default, Hash, PartialEq, Eq)]
#[repr(C)]
pub(crate) struct FileId {
    volume: u64,
    id: [u8; 16],
}

// Hold a directory against renames and reject junctions and symlinks.
#[cfg(windows)]
pub(crate) fn pin_directory(path: &Path) -> io::Result<fs::File> {
    use std::os::windows::fs::{MetadataExt, OpenOptionsExt};
    const READ_WRITE: u32 = 1 | 2;
    const NO_FOLLOW_BACKUP: u32 = 0x0020_0000 | 0x0200_0000;
    let file = fs::File::options()
        .read(true)
        .share_mode(READ_WRITE)
        .custom_flags(NO_FOLLOW_BACKUP)
        .open(path)?;
    let meta = file.metadata()?;
    if !meta.is_dir() || meta.file_attributes() & 0x400 != 0 {
        return Err(io::Error::other("expected a plain directory"));
    }
    Ok(file)
}

#[cfg(windows)]
fn info(path: &Path, _: &fs::Metadata) -> io::Result<(FileId, u64, u64)> {
    use std::os::windows::fs::OpenOptionsExt;
    const FILE_READ_ATTRIBUTES: u32 = 0x80;
    const FILE_FLAG_OPEN_REPARSE_POINT: u32 = 0x00200000;
    let file = fs::File::options()
        .access_mode(FILE_READ_ATTRIBUTES)
        .custom_flags(FILE_FLAG_OPEN_REPARSE_POINT)
        .open(path)?;
    file_info(&file).map(|(id, size, allocation, _)| (id, size, allocation))
}

#[cfg(windows)]
#[allow(unsafe_code)]
pub(crate) fn file_info(file: &fs::File) -> io::Result<(FileId, u64, u64, u32)> {
    use std::os::windows::io::AsRawHandle;
    use std::{ffi::c_void, mem::size_of};

    #[derive(Default)]
    #[repr(C)]
    struct Standard {
        allocation_size: i64,
        end_of_file: i64,
        links: u32,
        delete_pending: u8,
        directory: u8,
    }
    #[link(name = "kernel32")]
    unsafe extern "system" {
        fn GetFileInformationByHandleEx(
            handle: *mut c_void,
            class: i32,
            buffer: *mut c_void,
            size: u32,
        ) -> i32;
    }
    const FILE_STANDARD_INFO: i32 = 1;
    const FILE_ID_INFO: i32 = 18;
    let handle = file.as_raw_handle();
    let mut standard = Standard::default();
    let mut id = FileId::default();
    // SAFETY: The handle stays open and each output buffer matches its
    // Win32 information class in size, alignment and layout.
    let ok = unsafe {
        GetFileInformationByHandleEx(
            handle,
            FILE_STANDARD_INFO,
            (&raw mut standard).cast(),
            size_of::<Standard>() as u32,
        ) != 0
            && GetFileInformationByHandleEx(
                handle,
                FILE_ID_INFO,
                (&raw mut id).cast(),
                size_of::<FileId>() as u32,
            ) != 0
    };
    if !ok {
        return Err(io::Error::last_os_error());
    }
    Ok((
        id,
        standard.end_of_file as u64,
        standard.allocation_size as u64,
        standard.links,
    ))
}

#[cfg(windows)]
#[allow(unsafe_code)]
pub fn local_ntfs(file: &fs::File) -> bool {
    use std::{ffi::c_void, os::windows::io::AsRawHandle, ptr::null_mut};
    #[link(name = "kernel32")]
    unsafe extern "system" {
        fn GetFinalPathNameByHandleW(h: *mut c_void, path: *mut u16, len: u32, flags: u32) -> u32;
        fn GetVolumeInformationByHandleW(
            h: *mut c_void,
            volume: *mut u16,
            volume_len: u32,
            serial: *mut u32,
            max_component: *mut u32,
            flags: *mut u32,
            fs: *mut u16,
            fs_len: u32,
        ) -> i32;
    }
    const VOLUME_NAME_NT: u32 = 2;
    let handle = file.as_raw_handle();
    let mut name = [0; 1024];
    let mut fs = [0; 32];
    // SAFETY: the handle remains live, the two writable buffers are
    // bounded in UTF-16 units, and unused optional outputs are null.
    let size = unsafe {
        if GetVolumeInformationByHandleW(
            handle,
            null_mut(),
            0,
            null_mut(),
            null_mut(),
            null_mut(),
            fs.as_mut_ptr(),
            fs.len() as u32,
        ) == 0
            || !fs[..5].iter().copied().eq("NTFS\0".encode_utf16())
        {
            return false;
        }
        GetFinalPathNameByHandleW(handle, name.as_mut_ptr(), name.len() as u32, VOLUME_NAME_NT)
            as usize
    };
    if size == 0 || size >= name.len() {
        return false;
    }
    let Ok(path) = String::from_utf16(&name[..size]) else {
        return false;
    };
    path.strip_prefix(r"\Device\HarddiskVolume")
        .and_then(|s| s.split_once('\\'))
        .is_some_and(|(n, rest)| {
            !n.is_empty() && n.bytes().all(|c| c.is_ascii_digit()) && !rest.contains(':')
        })
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn bitcode_counts_only_links_in_the_latest_private_session() -> io::Result<()> {
        let root = std::env::temp_dir().join(format!("skyforge-bc-{}", std::process::id()));
        let base = root.join("base-cwd-v1/crate/s-first");
        let old = root.join("tree-a/crate/s-1");
        let new = root.join("tree-a/crate/s-2");
        for dir in [&base, &old, &new] {
            fs::create_dir_all(dir)?;
            fs::write(dir.join("dep-graph.bin"), b"graph")?;
        }
        let file = base.join("unit.pre-lto.bc");
        fs::write(&file, b"module")?;
        fs::hard_link(&file, old.join("unit.pre-lto.bc"))?;
        fs::hard_link(&file, new.join("unit.pre-lto.bc"))?;
        fs::copy(&file, new.join("new.pre-lto.bc"))?;
        let usage = measure(&root)?;
        fs::remove_dir_all(root)?;
        assert_eq!((usage.bitcode, usage.unique_bitcode), (4, 2));
        assert_eq!((usage.latest_bitcode, usage.baseline_bitcode_links), (2, 1));
        assert_eq!((usage.latest_objects, usage.baseline_links), (0, 0));
        Ok(())
    }

    #[test]
    fn distinguishes_links_from_copies() -> io::Result<()> {
        let root = std::env::temp_dir().join(format!("skyforge-storage-{}", std::process::id()));
        fs::create_dir(&root)?;
        let session = root.join("unit-a/s-final");
        fs::create_dir_all(&session)?;
        let object = session.join("a.o");
        fs::write(&object, [1u8; 8192])?;
        fs::write(session.join("dep-graph.bin"), b"graph")?;
        let working = root.join("unit-a/s-working");
        fs::create_dir(&working)?;
        fs::write(working.join("tmp.bc"), b"ignore")?;
        #[cfg(unix)]
        std::os::unix::fs::symlink(&root, root.join("loop"))?;
        let before = measure(&root)?;
        fs::hard_link(&object, root.join("link.obj"))?;
        fs::hard_link(&object, root.join("alias"))?;
        let linked = measure(&root)?;
        fs::copy(&object, root.join("copy.o"))?;
        let after = measure(&root)?;
        fs::remove_dir_all(&root)?;
        assert_eq!(measure(&root)?.logical, 0);
        assert_eq!(before.allocated, linked.allocated);
        assert_eq!(before.unique, linked.unique);
        assert_eq!(after.logical, 4 * 8192 + 5);
        assert_eq!(after.unique, 2 * 8192 + 5);
        assert_eq!((after.objects, after.unique_objects), (3, 2));
        assert_eq!((after.histories, after.sessions, after.bitcode), (1, 1, 0));
        Ok(())
    }
}
