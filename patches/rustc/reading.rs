//! Graph decoding returns owned data. The optional query adapter instead
//! passes its guarded mapping to rustc for the lifetime of OnDiskCache.
#[cfg(skyforge_query_view)]
extern crate sf_view_adapter;

use super::file_format::{self, OpenFile, OpenFileError};
use rustc_session::Session;
use std::{env, time::Instant};
include!("file_view.rs");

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

impl AsRef<[u8]> for Mapping {
    fn as_ref(&self) -> &[u8] {
        match self {
            Mapping::Stock(data) => data,
            Mapping::Guarded(view) => &view.data,
        }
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
            && let Some(view) = pin_parent(path)
                .and_then(|dir| guarded(path, self.verify, "dep-graph.bin", FILE_SHARE_READ.0, dir))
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
        let input = std::io::Cursor::new(opened.mmap.as_ref());
        if !frame::graph(input, opened.start_pos as u64).unwrap_or(false) {
            self.direct = false;
            return Err(OpenFileError::NotFoundOrHeaderMismatch);
        }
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
            && let Some(view) = pin_parent(path)
                .and_then(|dir| guarded(path, self.verify, "query-cache.bin", share, dir))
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
