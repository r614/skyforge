//! Recover temporary names when a linker diagnostic unwinds.
use std::fs::File;
use std::os::windows::fs::{MetadataExt, OpenOptionsExt};
use std::os::windows::io::AsRawHandle;
use std::path::{Path, PathBuf};
use windows::Win32::Foundation::HANDLE;
use windows::Win32::Storage::FileSystem::{
    DELETE, FILE_DISPOSITION_INFO, FILE_FLAG_OPEN_REPARSE_POINT, FILE_READ_ATTRIBUTES,
    FileDispositionInfo, SetFileInformationByHandle,
};

pub(super) fn open(path: &Path, rights: u32) -> Option<File> {
    File::options()
        .access_mode(FILE_READ_ATTRIBUTES.0 | rights)
        .custom_flags(FILE_FLAG_OPEN_REPARSE_POINT.0)
        .open(path)
        .ok()
}

fn identity(file: &File) -> Option<(u32, u64)> {
    let m = file.metadata().ok()?;
    if !m.is_file() || m.file_attributes() & 0x400 != 0 {
        return None;
    }
    Some((m.volume_serial_number()?, m.file_index()?))
}

/// Attribute-only handles share deletion with rustc's own cleanup.
/// Their lifetime prevents file IDs from being recycled during a link.
#[derive(Default)]
pub struct Pending(Vec<(PathBuf, File)>);

impl Pending {
    pub(super) fn track(&mut self, path: &Path) {
        if let Some(file) = open(path, 0) {
            self.0.push((path.to_owned(), file));
        }
    }
}

impl Drop for Pending {
    fn drop(&mut self) {
        if !std::thread::panicking() {
            return;
        }
        for (path, prior) in &self.0 {
            let (Some(expected), Some(current)) = (identity(prior), open(path, DELETE.0)) else {
                continue;
            };
            if identity(&current) != Some(expected) {
                continue;
            }
            // Delete through the checked handle without another path lookup.
            let info = FILE_DISPOSITION_INFO {
                DeleteFile: true.into(),
            };
            // SAFETY: current and the initialized structure outlive the
            // synchronous call, with the matching class and byte count.
            unsafe {
                let _ = SetFileInformationByHandle(
                    HANDLE(current.as_raw_handle()),
                    FileDispositionInfo,
                    (&raw const info).cast(),
                    size_of::<FILE_DISPOSITION_INFO>() as u32,
                );
            }
        }
    }
}
