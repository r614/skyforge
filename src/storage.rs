//! On-demand file accounting. A scan racing rustc's cleanup is approximate.
//! Allocation excludes directory overhead and can double-count shared extents.
use std::{collections::HashMap, ffi::OsStr, fs, io, path::Path};

#[derive(Default, Debug)]
pub struct Usage {
    pub histories: u64,
    pub sessions: u64,
    pub bitcode: u64,
    pub objects: u64,
    pub unique_objects: u64,
    /// File lengths summed over all paths.
    pub logical: u64,
    /// File lengths and filesystem allocation counted once per file identity.
    pub unique: u64,
    pub allocated: u64,
}

pub fn measure(path: &Path) -> io::Result<Usage> {
    let mut usage = Usage::default();
    let mut files = HashMap::new();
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
            usage.sessions += u64::from(name == "dep-graph.bin");
            usage.bitcode += u64::from(extension == Some("bc"));
            usage.objects += u64::from(object);
            usage.logical += length;
            // A hard link can have any extension. Count each identity as
            // an object if any name for it is an object, regardless of order.
            let seen_object = files.entry(id).or_insert_with(|| {
                usage.unique += length;
                usage.allocated += allocated;
                false
            });
            if object && !*seen_object {
                usage.unique_objects += 1;
                *seen_object = true;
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
#[derive(Default, Hash, PartialEq, Eq)]
#[repr(C)]
struct FileId {
    volume: u64,
    id: [u8; 16],
}

#[cfg(windows)]
#[allow(unsafe_code)]
fn info(path: &Path, _: &fs::Metadata) -> io::Result<(FileId, u64, u64)> {
    use std::os::windows::{fs::OpenOptionsExt, io::AsRawHandle};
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
    const FILE_READ_ATTRIBUTES: u32 = 0x80;
    const FILE_FLAG_OPEN_REPARSE_POINT: u32 = 0x00200000;
    const FILE_STANDARD_INFO: i32 = 1;
    const FILE_ID_INFO: i32 = 18;
    let file = fs::File::options()
        .access_mode(FILE_READ_ATTRIBUTES)
        .custom_flags(FILE_FLAG_OPEN_REPARSE_POINT)
        .open(path)?;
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
    ))
}

#[cfg(test)]
mod tests {
    use super::*;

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
