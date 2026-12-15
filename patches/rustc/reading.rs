//! Graph decoding returns owned data. The optional query adapter instead
//! passes its guarded mapping to rustc for the lifetime of OnDiskCache.
extern crate memmap2;
#[cfg(skyforge_query_view)]
extern crate sf_view_adapter;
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
use super::file_format::{self, OpenFile, OpenFileError};
use rustc_data_structures::memmap::Mmap;
use rustc_session::Session;
use std::{
    env,
    fs::File,
    os::windows::{
        fs::{MetadataExt, OpenOptionsExt},
        io::AsRawHandle,
    },
    path::Path,
    time::Instant,
};

mod frame {
    include!("frame.rs");
}

pub(super) fn query_frame(data: &[u8], start_pos: usize) -> bool {
    frame::valid(std::io::Cursor::new(data), start_pos as u64, true).unwrap_or(false)
}

pub(super) enum Mapping {
    Stock(Mmap),
    Guarded(View),
}

// Keep the fields private and in this order. Unmap before releasing
// either guard, including when header checking or decoding fails.
pub(super) struct View {
    data: memmap2::Mmap,
    _file: File,
    _directory: File,
}

impl AsRef<[u8]> for Mapping {
    fn as_ref(&self) -> &[u8] {
        match self {
            Mapping::Stock(data) => data,
            Mapping::Guarded(view) => &view.data,
        }
    }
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
    if !name.iter().copied().eq(leaf.encode_utf16()) {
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

fn guarded(path: &Path, verify: bool, leaf: &str, share: u32) -> Option<View> {
    if share & FILE_SHARE_WRITE.0 != 0 {
        return None;
    }
    // rustc holds a shared session lock. Also pin the final directory
    // against rename and reject redirections at the directory and file.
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
    local_file(&directory, &file, leaf)?;
    // SAFETY: on local NTFS, exclude writers and writable mappings through
    // every name. Both mappings use the same open file. A permitted unlink
    // cannot change the bytes in an existing mapping of that file object.
    let data = unsafe { memmap2::MmapOptions::new().map(&file) }.ok()?;
    if verify {
        // SAFETY: the original guarded handle outlives the stock view.
        let stock = unsafe { Mmap::map(file.try_clone().ok()?) }.ok()?;
        assert!(&data[..] == &stock[..], "incremental mapping mismatch");
    }
    Some(View {
        data,
        _file: file,
        _directory: directory,
    })
}

// The graph view is gone before normal phase samples. Capture private
// commitment at the same two points on both paths, only when tracing.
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

#[derive(Default)]
pub(super) struct Reader {
    #[cfg(skyforge_query_view)]
    query: bool,
    #[cfg(skyforge_query_view)]
    accepted: bool,
    read: bool,
    verify: bool,
    trace: bool,
    bytes: usize,
    direct: bool,
    fallback: bool,
    decode_us: Option<u128>,
    before: usize,
    mapped: usize,
}

impl Reader {
    pub(super) fn new(sess: &Session) -> Self {
        Self::configured(sess, "SKYFORGE_GRAPH_READ")
    }

    fn configured(sess: &Session, flag: &str) -> Self {
        if !sess.opts.test
            || !sess.target.is_like_msvc
            || sess.opts.target_triple.to_string() != "x86_64-pc-windows-msvc"
        {
            return Self::default();
        }
        let (read, verify) = match env::var(flag).as_deref() {
            Ok("control") => (false, false),
            Ok("read") => (true, false),
            Ok("verify") => (true, true),
            _ => return Self::default(),
        };
        let trace = env::var_os("SKYFORGE_TRACE").is_some()
            || env::var_os("SKYFORGE_SESSION_TRACE").is_some();
        Self {
            read,
            verify,
            trace,
            ..Self::default()
        }
    }

    pub(super) fn open(
        &mut self,
        sess: &Session,
        path: &Path,
    ) -> Result<OpenFile<Mapping>, OpenFileError> {
        if self.trace {
            self.before = private();
        }
        let opened = if self.read
            && let Some(view) = guarded(path, self.verify, r"\dep-graph.bin", FILE_SHARE_READ.0)
        {
            let opened = file_format::check_header(sess, path, Mapping::Guarded(view))?;
            self.direct = true;
            opened
        } else {
            self.fallback = self.read;
            let OpenFile { mmap, start_pos } = file_format::open_incremental_file(sess, path)?;
            OpenFile {
                mmap: Mapping::Stock(mmap),
                start_pos,
            }
        };
        if self.trace {
            self.mapped = private();
            self.bytes = opened.mmap.as_ref().len();
        }
        Ok(opened)
    }

    pub(super) fn decode(
        &mut self,
        decode: impl FnOnce() -> std::sync::Arc<rustc_middle::dep_graph::SerializedDepGraph>,
    ) -> std::sync::Arc<rustc_middle::dep_graph::SerializedDepGraph> {
        let start = self.trace.then(Instant::now);
        let graph = decode();
        self.decode_us = start.map(|t| t.elapsed().as_micros());
        if self.trace {
            crate::graph::causes::observe(&graph);
        }
        graph
    }
}

#[cfg(skyforge_query_view)]
impl Reader {
    pub(super) fn queries(sess: &Session) -> Self {
        let mut reader = Self::configured(sess, "SKYFORGE_QUERY_VIEW");
        reader.query = true;
        reader
    }

    pub(super) fn open_queries(
        &mut self,
        sess: &Session,
        path: &Path,
    ) -> Result<OpenFile, OpenFileError> {
        use self::windows::Win32::Storage::FileSystem::FILE_SHARE_DELETE;
        if self.trace {
            self.before = private();
        }
        // Allow cleanup to retire an old name. The pinned memmap2 0.2.3
        // Windows mapping owns a duplicate of the same deny-write handle.
        // That guard travels with the map, including on failure or unwind.
        let share = FILE_SHARE_READ.0 | FILE_SHARE_DELETE.0;
        let opened = if self.read
            && let Some(view) = guarded(path, self.verify, r"\query-cache.bin", share)
        {
            let identity = (view.data.as_ptr(), view.data.len());
            let map = sf_view_adapter::into_mmap(view.data);
            assert_eq!(identity, (map.as_ptr(), map.len()));
            let opened = file_format::check_header(sess, path, map)?;
            self.direct = true;
            opened
        } else if self.read {
            // A racing writer could have prevented the reservation. Do
            // not open those same bytes again without a guard. Fall back
            // to an empty graph and query index as a pair.
            self.fallback = true;
            return Err(OpenFileError::NotFoundOrHeaderMismatch);
        } else {
            file_format::open_incremental_file(sess, path)?
        };
        if self.trace {
            self.mapped = private();
            self.bytes = opened.mmap.len();
        }
        Ok(opened)
    }

    pub(super) fn load_queries<T>(
        &mut self,
        decode: impl FnOnce() -> Result<T, ()>,
    ) -> Result<T, ()> {
        let start = self.trace.then(Instant::now);
        let result = decode();
        self.decode_us = start.map(|t| t.elapsed().as_micros());
        self.accepted = result.is_ok();
        result
    }
}

impl Drop for Reader {
    fn drop(&mut self) {
        if self.trace {
            #[cfg(skyforge_query_view)]
            if self.query {
                eprintln!(
                    "skyforge: measurements query_view_bytes={} query_view_read={} query_view_verified={} query_view_fallback={} query_cache_loaded={} query_index_us={} query_before_private={} query_mapped_private={}",
                    self.bytes,
                    u8::from(self.direct),
                    u8::from(self.verify && self.direct),
                    u8::from(self.fallback),
                    u8::from(self.accepted),
                    self.decode_us.unwrap_or_default(),
                    self.before,
                    self.mapped,
                );
                return;
            }
            eprintln!(
                "skyforge: measurements graph_read_bytes={} graph_read_only={} graph_read_verified={} graph_read_fallback={} graph_decoded={} graph_decode_us={} graph_before_private={} graph_mapped_private={}",
                self.bytes,
                u8::from(self.direct),
                u8::from(self.verify && self.direct),
                u8::from(self.fallback),
                u8::from(self.decode_us.is_some()),
                self.decode_us.unwrap_or_default(),
                self.before,
                self.mapped,
            );
        }
    }
}
