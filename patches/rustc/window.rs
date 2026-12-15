//! Compare a complete encoder stream with one exclusively claimed scratch
//! file. Only its bytes can be reused. rustc still computes every record.
extern crate memmap2;
extern crate windows;

use self::windows::Win32::{
    Foundation::HANDLE,
    Storage::FileSystem::{
        FILE_FLAG_BACKUP_SEMANTICS, FILE_FLAG_OPEN_REPARSE_POINT, FILE_READ_ATTRIBUTES,
        FILE_SHARE_DELETE, FILE_SHARE_READ, FILE_SHARE_WRITE, GetFinalPathNameByHandleW,
        GetVolumeInformationByHandleW, VOLUME_NAME_NT,
    },
};
use super::{BLOCK, REPARSE_POINT, SPARE};
use std::{
    env,
    fs::{self, File, Metadata},
    io::{self, Seek, SeekFrom, Write},
    ops::Range,
    os::windows::{
        fs::{MetadataExt, OpenOptionsExt},
        io::AsRawHandle,
    },
    path::Path,
};

const WINDOW: usize = 4 * 1024 * 1024;
const PAGE: usize = 4096;
const MAX_SPANS: usize = 32;

#[derive(Clone, Copy, PartialEq)]
pub(super) enum Mode {
    Stream,
    Window,
    Verify,
}

// Pin both directory names against rename. No delta claims on a network
// share, reparse point, alternate stream, or non-NTFS volume.
struct Pins {
    _root: File,
    _session: File,
    volume: u32,
}

fn directory(path: &Path) -> Option<File> {
    let f = File::options()
        .read(true)
        .share_mode(FILE_SHARE_READ.0 | FILE_SHARE_WRITE.0)
        .custom_flags(FILE_FLAG_OPEN_REPARSE_POINT.0 | FILE_FLAG_BACKUP_SEMANTICS.0)
        .open(path)
        .ok()?;
    let m = f.metadata().ok()?;
    (m.is_dir() && m.file_attributes() & REPARSE_POINT == 0).then_some(f)
}

fn resolved(f: &File) -> Option<String> {
    let mut path = [0; 1024];
    // SAFETY: the live handle and bounded buffer outlive the call.
    let n =
        unsafe { GetFinalPathNameByHandleW(HANDLE(f.as_raw_handle()), &mut path, VOLUME_NAME_NT) }
            as usize;
    if n == 0 || n >= path.len() {
        return None;
    }
    String::from_utf16(&path[..n]).ok()
}

impl Pins {
    fn acquire(dir: &Path) -> Option<Self> {
        let root = directory(dir.parent()?)?;
        let session = directory(dir)?;
        let parent = resolved(&root)?;
        let (disk, _) = parent
            .strip_prefix(r"\Device\HarddiskVolume")?
            .split_once('\\')?;
        if disk.is_empty()
            || !disk.bytes().all(|c| c.is_ascii_digit())
            || parent.contains(':')
            || resolved(&session)? != format!(r"{parent}\{}", dir.file_name()?.to_str()?)
        {
            return None;
        }
        let mut fs = [0; 32];
        // SAFETY: the open directory and output slice live through the call.
        unsafe {
            GetVolumeInformationByHandleW(
                HANDLE(session.as_raw_handle()),
                None,
                None,
                None,
                None,
                Some(&mut fs),
            )
        }
        .ok()?;
        if !fs[..5].iter().copied().eq("NTFS\0".encode_utf16()) {
            return None;
        }
        let volume = session.metadata().ok()?.volume_serial_number()?;
        Some(Self {
            _root: root,
            _session: session,
            volume,
        })
    }

    fn identity(&self, meta: &Metadata) -> Option<u64> {
        if !meta.is_file()
            || meta.file_attributes() & REPARSE_POINT != 0
            || meta.permissions().readonly()
            || meta.number_of_links()? != 1
            || meta.volume_serial_number()? != self.volume
        {
            return None;
        }
        meta.file_index()
    }
}

// Only rustc's garbage collector calls this, under the retired session's
// exclusive lock. The spare cannot be claimed while both names exist.
pub(super) fn retire(dir: &Path) -> Option<()> {
    if !super::finalized(dir.file_name()?.to_str()?.as_bytes()) {
        return None;
    }
    let pins = Pins::acquire(dir)?;
    let graph = dir.join("dep-graph.bin");
    let file = File::options()
        .read(true)
        .share_mode(FILE_SHARE_READ.0 | FILE_SHARE_DELETE.0)
        .custom_flags(FILE_FLAG_OPEN_REPARSE_POINT.0)
        .open(&graph)
        .ok()?;
    pins.identity(&file.metadata().ok()?)?;
    fs::hard_link(graph, dir.parent()?.join(SPARE)).ok()
}

pub(super) struct State {
    view: Option<memmap2::Mmap>,
    pins: Pins,
    mode: Mode,
    old_len: u64,
    spans: Vec<Range<u64>>,
    used: usize,
    views: u64,
    matched: u64,
    changed: u64,
    fallback: bool,
}

impl State {
    pub(super) fn reserve(path: &Path, mode: Mode) -> io::Result<Option<Self>> {
        // try_exists follows links. A dangling link is still occupied.
        match fs::symlink_metadata(path) {
            Err(e) if e.kind() == io::ErrorKind::NotFound => {}
            Err(e) => return Err(e),
            Ok(_) => return Err(io::Error::other("occupied graph stage")),
        }
        let dir = path.parent().unwrap();
        if path.file_name() != Some("dep-graph.part.bin".as_ref())
            || !dir
                .file_name()
                .and_then(|n| n.to_str())
                .is_some_and(|s| s.starts_with("s-") && s.ends_with("-working") && !s.contains(':'))
        {
            return Ok(None);
        }
        let Some(pins) = Pins::acquire(dir) else {
            return Ok(None);
        };
        Ok(Some(Self {
            view: None,
            pins,
            mode,
            old_len: 0,
            spans: Vec::new(),
            used: 0,
            views: 0,
            matched: 0,
            changed: 0,
            fallback: false,
        }))
    }

    // spare::claim obtained exclusive data access before the rename.
    // Recheck the actual private name via an attribute-only handle. After
    // the move a failure must abort, never truncate an uncertain name.
    pub(super) fn claimed(&mut self, file: &File, path: &Path, len: u64) -> io::Result<()> {
        let name = File::options()
            .access_mode(FILE_READ_ATTRIBUTES.0)
            .custom_flags(FILE_FLAG_OPEN_REPARSE_POINT.0)
            .open(path)?;
        let meta = file.metadata()?;
        let id = self.pins.identity(&meta);
        if id.is_none() || id != self.pins.identity(&name.metadata()?) || meta.len() != len {
            return Err(io::Error::other("graph scratch changed during claim"));
        }
        self.old_len = len;
        Ok(())
    }

    fn covered(&self) -> u64 {
        self.matched + self.changed
    }

    fn map(&mut self, file: &File) -> bool {
        let at = self.covered();
        if at >= self.old_len {
            return false;
        }
        debug_assert_eq!(at % WINDOW as u64, 0);
        let len = (self.old_len - at).min(WINDOW as u64) as usize;
        // SAFETY: this single-link local NTFS file is exclusively open
        // for data access. No second writer or writable mapping can
        // coexist. All our writes happen only after dropping the view.
        self.view = unsafe { memmap2::MmapOptions::new().offset(at).len(len).map(file) }.ok();
        if self.view.is_some() {
            self.views += 1;
            true
        } else {
            false
        }
    }

    fn queue(&mut self, buffer: &mut [u8], part: &[u8]) -> bool {
        let Some(slot) = buffer.get_mut(self.used..self.used + part.len()) else {
            return false;
        };
        let at = self.covered();
        let end = at + part.len() as u64;
        if let Some(last) = self.spans.last_mut()
            && last.end == at
        {
            last.end = end;
        } else if self.spans.len() < MAX_SPANS {
            self.spans.push(at..end);
        } else {
            return false;
        }
        slot.copy_from_slice(part);
        self.used += part.len();
        self.changed += part.len() as u64;
        true
    }

    fn apply(&mut self, file: &mut File, buffer: &[u8]) -> io::Result<()> {
        drop(self.view.take());
        let mut pos = 0;
        for span in self.spans.drain(..) {
            let end = pos + (span.end - span.start) as usize;
            file.seek(SeekFrom::Start(span.start))?;
            file.write_all(&buffer[pos..end])?;
            pos = end;
        }
        debug_assert_eq!(pos, self.used);
        self.used = 0;
        Ok(())
    }

    // Return exactly the consumed prefix. When mapping becomes unsafe or
    // expensive, commit only that prefix and continue with the ordinary
    // buffered comparison at the first unconsumed byte.
    pub(super) fn accept(
        &mut self,
        file: &mut File,
        buffer: &mut [u8],
        mut bytes: &[u8],
    ) -> io::Result<usize> {
        if self.mode == Mode::Stream || self.fallback {
            return Ok(0);
        }
        let start = self.covered();
        'consume: while !bytes.is_empty() {
            if self.view.is_none() && !self.map(file) {
                self.fallback = true;
                break;
            }
            let view = self.view.as_ref().unwrap();
            let len = view.len();
            let pos = (self.covered() % WINDOW as u64) as usize;
            let n = bytes.len().min(BLOCK).min(len - pos);
            if view[pos..pos + n] == bytes[..n] {
                self.matched += n as u64;
            } else {
                let mut i = 0;
                while i < n {
                    let at = pos + i;
                    let size = (PAGE - at % PAGE).min(n - i);
                    let part = &bytes[i..i + size];
                    if &self.view.as_ref().unwrap()[at..at + size] == part {
                        self.matched += size as u64;
                    } else if !self.queue(buffer, part) {
                        self.fallback = true;
                        break 'consume;
                    }
                    i += size;
                }
            }
            if pos + n == len {
                self.apply(file, buffer)?;
            }
            bytes = &bytes[n..];
        }
        if self.fallback {
            self.apply(file, buffer)?;
            file.seek(SeekFrom::Start(self.covered()))?;
        }
        Ok((self.covered() - start) as usize)
    }

    pub(super) fn finish(&mut self, file: &mut File, buffer: &[u8]) -> io::Result<u64> {
        self.apply(file, buffer)?;
        Ok(self.changed)
    }

    pub(super) fn report(&self) {
        eprintln!(
            "skyforge: measurements delta_claimed=1 delta_views={} delta_matched_bytes={} delta_changed_bytes={} delta_fallback={}",
            self.views,
            self.matched,
            self.changed,
            u8::from(self.fallback),
        );
    }
}

pub(super) fn unavailable() {
    if env::var_os("SKYFORGE_TRACE").is_some() || env::var_os("SKYFORGE_SESSION_TRACE").is_some() {
        eprintln!(
            "skyforge: measurements delta_claimed=0 delta_views=0 delta_matched_bytes=0 delta_changed_bytes=0 delta_fallback=1"
        );
    }
}
