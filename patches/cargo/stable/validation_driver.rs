//! Bind an overlapping validation to the same NTFS data stream. Groups
//! hash their driver's bytes. A detached session can instead hold a
//! continuous deny-write handle spanning first resolution through reuse.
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
        let (_, identity) = open(path, false)?;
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
        let (file, identity) = open(&self.path, false)?;
        (identity == self.identity).then_some((file, self.expected))
    }
}

// A new file with the same name, size and timestamp must invalidate the
// graph. Keep the old handle open so NTFS cannot recycle its file ID.
// Sharing DELETE permits atomic compiler replacement between invocations.
pub(in super::super) struct Pinned {
    _file: File,
    identity: Hash,
}

impl Pinned {
    pub(in super::super) fn capture(path: &Path) -> Option<Self> {
        let (file, identity) = open(path, true)?;
        Some(Self { _file: file, identity })
    }

    pub(in super::super) fn matches(&self, path: &Path) -> bool {
        open(path, true).is_some_and(|(_, id)| id == self.identity)
    }
}

#[cfg(not(windows))]
fn open(_: &Path, _: bool) -> Option<(File, Hash)> {
    None
}

#[cfg(windows)]
fn open(path: &Path, allow_replace: bool) -> Option<(File, Hash)> {
    use std::os::windows::{fs::OpenOptionsExt, io::AsRawHandle};
    use std::ptr::null_mut;
    use windows_sys::Win32::Storage::FileSystem::{
        FILE_FLAG_OPEN_REPARSE_POINT, FILE_ID_INFO, FILE_SHARE_DELETE, FILE_SHARE_READ, FileIdInfo,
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
    // Always deny writes. Overlapping validators must also exclude deletes
    // during their handshake. A conflicting writer forces private hashing.
    let file = File::options()
        .read(true)
        .share_mode(FILE_SHARE_READ | if allow_replace { FILE_SHARE_DELETE } else { 0 })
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
