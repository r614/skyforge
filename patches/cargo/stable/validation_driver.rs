//! Bind an overlapping validation to the same NTFS data stream. Identity
//! selects a group only. Every group still reads and hashes the entire file.
use blake3::{Hash, Hasher};
use std::fs::File;
use std::path::{Path, PathBuf};

pub(super) struct Driver {
    path: PathBuf,
    expected: Hash,
    identity: Hash,
}

impl Driver {
    pub(super) fn capture(path: &Path, expected: Hash, key: &mut Hasher) -> Option<Self> {
        let (_, identity) = open(path)?;
        key.update(b"D");
        super::field(key, path);
        key.update(identity.as_bytes());
        key.update(expected.as_bytes());
        Some(Self {
            path: path.to_owned(),
            expected,
            identity,
        })
    }

    pub(super) fn pin(&self) -> Option<(File, Hash)> {
        let (file, identity) = open(&self.path)?;
        (identity == self.identity).then_some((file, self.expected))
    }
}

#[cfg(not(windows))]
fn open(_: &Path) -> Option<(File, Hash)> {
    None
}

#[cfg(windows)]
fn open(path: &Path) -> Option<(File, Hash)> {
    use std::os::windows::{fs::OpenOptionsExt, io::AsRawHandle};
    use std::ptr::null_mut;
    use windows_sys::Win32::Storage::FileSystem::{
        FILE_FLAG_OPEN_REPARSE_POINT, FILE_ID_INFO, FILE_SHARE_READ, FileIdInfo,
        GetFileInformationByHandleEx, GetFinalPathNameByHandleW, GetVolumeInformationByHandleW,
        VOLUME_NAME_NT,
    };

    if !path.is_absolute()
        || path
            .ancestors()
            .skip(1)
            .any(|dir| super::kind(dir).ok() != Some(super::Kind::Directory))
    {
        return None;
    }
    // Deny writes and deletes for the duration of this check only. A
    // conflicting open, including a writable mapping, forces private hashing.
    let file = File::options()
        .read(true)
        .share_mode(FILE_SHARE_READ)
        .custom_flags(FILE_FLAG_OPEN_REPARSE_POINT)
        .open(path)
        .ok()?;
    if super::classify(path, &file.metadata().ok()?).ok()? != super::Kind::File {
        return None;
    }

    let handle = file.as_raw_handle();
    let mut id = FILE_ID_INFO::default();
    let mut fs = [0u16; 32];
    let mut name = [0u16; 1024];
    // SAFETY: the file remains open. All output buffers are writable,
    // with FILE_ID_INFO sized in bytes and the strings in UTF-16 units.
    let n = unsafe {
        if GetFileInformationByHandleEx(
            handle,
            FileIdInfo,
            (&raw mut id).cast(),
            std::mem::size_of::<FILE_ID_INFO>() as u32,
        ) == 0
            || GetVolumeInformationByHandleW(
                handle,
                null_mut(),
                0,
                null_mut(),
                null_mut(),
                null_mut(),
                fs.as_mut_ptr(),
                fs.len() as u32,
            ) == 0
        {
            return None;
        }
        GetFinalPathNameByHandleW(handle, name.as_mut_ptr(), name.len() as u32, VOLUME_NAME_NT)
    } as usize;
    if n == 0 || n >= name.len() || !fs[..5].iter().copied().eq("NTFS\0".encode_utf16()) {
        return None;
    }
    // Exclude network providers and alternate streams, which may have the
    // same file ID. Include the resolved device as well as the volume serial.
    let resolved = String::from_utf16(&name[..n]).ok()?;
    let (disk, leaf) = resolved
        .strip_prefix(r"\Device\HarddiskVolume")?
        .split_once('\\')?;
    if disk.is_empty() || !disk.bytes().all(|b| b.is_ascii_digit()) || leaf.contains(':') {
        return None;
    }
    let mut identity = Hasher::new_derive_key("Skyforge overlapping driver handles v1");
    identity.update(&id.VolumeSerialNumber.to_le_bytes());
    identity.update(&id.FileId.Identifier);
    identity.update(resolved.as_bytes());
    Some((file, identity.finalize()))
}
