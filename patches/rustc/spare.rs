//! Nonblocking claim of one NTFS scratch file. Tested independently of rustc.
use std::fs::{self, File};
use std::os::windows::fs::{MetadataExt, OpenOptionsExt};
use std::path::Path;

const SHARE_DELETE: u32 = 4;
const OPEN_REPARSE_POINT: u32 = 0x0020_0000;
const REPARSE_POINT: u32 = 0x400;

pub(super) fn claim(spare: &Path, private: &Path) -> Option<(File, u64)> {
    // Acquire exclusive data access *before* moving. Two ordinary Windows
    // renames can both open the same source for delete, then move that same
    // file twice, taking it out of the first compiler's private directory.
    // Keep delete sharing so our rename and rustc's eventual rename work.
    let file = File::options()
        .read(true)
        .write(true)
        .custom_flags(OPEN_REPARSE_POINT)
        .share_mode(SHARE_DELETE)
        .open(spare)
        .ok()?;
    let m = file.metadata().ok()?;
    if !m.is_file() || m.file_attributes() & REPARSE_POINT != 0 || m.number_of_links() != Some(1) {
        return None;
    }
    fs::rename(spare, private).ok()?;
    Some((file, m.len()))
}
