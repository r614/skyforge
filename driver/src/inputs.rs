//! Observe rustc's own loaders. Never memoize paths or return stale bytes.
use rustc_data_structures::owned_slice::OwnedSlice;
use rustc_metadata::creader::{MetadataLoader, MetadataLoaderDyn};
use rustc_span::source_map::{FileLoader, RealFileLoader};
use rustc_target::spec::Target;
use std::{
    io,
    path::{Path, PathBuf},
    sync::{
        atomic::{AtomicU64, Ordering::Relaxed},
        Arc,
    },
    time::Instant,
};

#[derive(Default)]
struct Timer {
    calls: AtomicU64,
    ns: AtomicU64,
}

impl Timer {
    fn observe<T>(&self, op: impl FnOnce() -> T) -> T {
        let start = Instant::now();
        let result = op();
        self.ns
            .fetch_add(start.elapsed().as_nanos() as u64, Relaxed);
        self.calls.fetch_add(1, Relaxed);
        result
    }
}

#[derive(Default)]
pub struct Stats {
    lookups: Timer,
    sources: Timer,
    metadata: Timer,
}

impl Stats {
    pub fn report(&self) {
        for (label, timer) in [
            ("lookup", &self.lookups),
            ("source", &self.sources),
            ("metadata", &self.metadata),
        ] {
            eprintln!(
                "skyforge: measurements {label}_calls={} {label}_us={}",
                timer.calls.load(Relaxed),
                timer.ns.load(Relaxed) / 1000
            );
        }
    }
}

pub struct Sources(pub Arc<Stats>);

impl FileLoader for Sources {
    fn file_exists(&self, path: &Path) -> bool {
        self.0.lookups.observe(|| RealFileLoader.file_exists(path))
    }
    fn read_file(&self, path: &Path) -> io::Result<String> {
        self.0.sources.observe(|| RealFileLoader.read_file(path))
    }
    fn read_binary_file(&self, path: &Path) -> io::Result<Arc<[u8]>> {
        self.0
            .sources
            .observe(|| RealFileLoader.read_binary_file(path))
    }
    fn current_directory(&self) -> io::Result<PathBuf> {
        RealFileLoader.current_directory()
    }
}

pub struct Metadata(pub Arc<Stats>, pub Box<MetadataLoaderDyn>);

impl MetadataLoader for Metadata {
    fn get_rlib_metadata(&self, target: &Target, path: &Path) -> Result<OwnedSlice, String> {
        self.0
            .metadata
            .observe(|| self.1.get_rlib_metadata(target, path))
    }
    fn get_dylib_metadata(&self, target: &Target, path: &Path) -> Result<OwnedSlice, String> {
        self.0
            .metadata
            .observe(|| self.1.get_dylib_metadata(target, path))
    }
}
