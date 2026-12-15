//! Recover temporary names after a failed link and clean up the
//! short-lived objects sent as verbatim arguments with retained inputs.
use rustc_session::Session;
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

pub(super) fn identity(file: &File) -> Option<(u32, u64)> {
    identity_of(&file.metadata().ok()?)
}

pub(super) fn identity_of(m: &std::fs::Metadata) -> Option<(u32, u64)> {
    if !m.is_file() || m.file_attributes() & 0x400 != 0 {
        return None;
    }
    Some((m.volume_serial_number()?, m.file_index()?))
}

/// Attribute-only handles share deletion with rustc's own cleanup.
/// Their lifetime prevents file IDs from being recycled during a link.
#[derive(Default)]
pub struct Pending {
    paths: Vec<(PathBuf, File)>,
    missed: usize,
    after_link: bool,
}

impl Pending {
    pub(super) fn retire(path: &Path, previous: File) -> bool {
        let mut old = Self::default();
        old.paths.push((path.to_owned(), previous));
        old.remove();
        old.missed == 0
    }

    pub(super) fn clean_after_link(&mut self) {
        self.after_link = true;
    }

    pub(super) fn track(&mut self, path: &Path) {
        if let Some(file) = open(path, 0) {
            self.paths.push((path.to_owned(), file));
        } else {
            self.missed += 1;
        }
    }

    pub fn finish(mut self, sess: &Session) {
        if self.after_link {
            self.remove();
            if self.missed != 0 {
                sess.dcx().err(format!(
                    "could not safely remove {} temporary linker inputs",
                    self.missed
                ));
            }
        }
    }

    fn remove(&mut self) {
        for (path, prior) in self.paths.drain(..) {
            let (Some(expected), Some(current)) = (identity(&prior), open(&path, DELETE.0)) else {
                self.missed += 1;
                continue;
            };
            if identity(&current) != Some(expected) {
                self.missed += 1;
                continue;
            }
            // Delete through the checked handle without another path lookup.
            let info = FILE_DISPOSITION_INFO {
                DeleteFile: true.into(),
            };
            // SAFETY: current and the initialized structure outlive the
            // synchronous call, with the matching class and byte count.
            let removed = unsafe {
                SetFileInformationByHandle(
                    HANDLE(current.as_raw_handle()),
                    FileDispositionInfo,
                    (&raw const info).cast(),
                    size_of::<FILE_DISPOSITION_INFO>() as u32,
                )
            };
            self.missed += usize::from(removed.is_err());
        }
    }
}

impl Drop for Pending {
    fn drop(&mut self) {
        if std::thread::panicking() {
            self.remove();
        }
    }
}
