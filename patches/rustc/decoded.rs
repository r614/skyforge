//! Per-CStore settings. Neither the metadata nor a source-file reference
//! escapes the current compilation. Only tracing needs shared counters.
use rustc_session::Session;
use std::env;
use std::sync::Arc;
use std::sync::atomic::{AtomicUsize, Ordering::Relaxed};

#[derive(Clone, Default)]
pub(crate) struct Policy {
    pub(crate) roots: bool,
    pub(crate) spans: bool,
    pub(crate) verify: bool,
    counts: Option<Arc<Counts>>,
}

impl Policy {
    pub(crate) fn new(sess: &Session) -> Self {
        if !sess.opts.test || sess.opts.incremental.is_none() {
            return Self::default();
        }
        let (roots, spans, verify) = match env::var("SKYFORGE_DECODED").as_deref() {
            Ok("roots") => (true, false, false),
            Ok("spans") => (false, true, false),
            Ok("both") => (true, true, false),
            Ok("verify") => (true, true, true),
            _ => return Self::default(),
        };
        let trace = env::var_os("SKYFORGE_TRACE").is_some()
            || env::var_os("SKYFORGE_SESSION_TRACE").is_some();
        let counts = trace.then(|| {
            Arc::new(Counts {
                verify,
                roots: AtomicUsize::new(0),
                tables: AtomicUsize::new(0),
                filenames: AtomicUsize::new(0),
                spans: AtomicUsize::new(0),
            })
        });
        Self { roots, spans, verify, counts }
    }

    pub(crate) fn root(&self) {
        if let Some(counts) = &self.counts {
            counts.roots.fetch_add(1, Relaxed);
        }
    }

    pub(crate) fn table(&self, filenames: usize) {
        if let Some(counts) = &self.counts {
            counts.tables.fetch_add(1, Relaxed);
            counts.filenames.fetch_add(filenames, Relaxed);
        }
    }

    #[inline]
    pub(crate) fn span(&self) {
        if let Some(counts) = &self.counts {
            counts.spans.fetch_add(1, Relaxed);
        }
    }
}

struct Counts {
    verify: bool,
    roots: AtomicUsize,
    tables: AtomicUsize,
    filenames: AtomicUsize,
    spans: AtomicUsize,
}

impl Drop for Counts {
    fn drop(&mut self) {
        let roots = *self.roots.get_mut();
        let tables = *self.tables.get_mut();
        let filenames = *self.filenames.get_mut();
        let spans = *self.spans.get_mut();
        let verified = if self.verify { roots + tables + spans } else { 0 };
        eprintln!(
            "skyforge: measurements decoded_roots={roots} decoded_tables={tables} \
             decoded_filenames={filenames} decoded_spans={spans} decoded_verified={verified}"
        );
    }
}
