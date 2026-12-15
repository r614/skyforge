//! Measure only out-of-line source modules parsed by the expansion thread.
//! No session data, source bytes or paths survive the invocation.
use std::cell::Cell;
use std::marker::PhantomData;
use std::path::Path;
use std::time::{Duration, Instant};

use rustc_session::Session;
use rustc_session::parse::ParseSess;
use rustc_span::Span;

use crate::{
    Parser, StripTokens, load_parser_source, new_parser_from_source_file, unwrap_or_emit_fatal,
};

// Instant uses QPC on Windows. Count cycles separately: thread time has a
// coarse tick, and converting cycles to seconds is invalid on a hybrid CPU.
#[cfg(windows)]
#[allow(unsafe_code)]
fn cycles() -> Option<u64> {
    use std::ffi::c_void;

    #[link(name = "kernel32")]
    unsafe extern "system" {
        fn GetCurrentThread() -> *mut c_void;
        fn QueryThreadCycleTime(thread: *mut c_void, count: *mut u64) -> i32;
    }

    let mut count = 0;
    // SAFETY: the current thread pseudo-handle is valid for this synchronous
    // query and count is writable and aligned for the duration of the call.
    let ok = unsafe { QueryThreadCycleTime(GetCurrentThread(), &mut count) };
    (ok != 0).then_some(count)
}

#[cfg(not(windows))]
fn cycles() -> Option<u64> {
    None
}

#[derive(Clone, Copy)]
struct Stamp {
    at: Instant,
    cycles: Option<u64>,
}

impl Stamp {
    fn now() -> Self {
        Self {
            at: Instant::now(),
            cycles: cycles(),
        }
    }
}

#[derive(Clone, Copy)]
struct Cost {
    wall: Duration,
    cycles: Option<u64>,
}

impl Cost {
    const ZERO: Self = Self {
        wall: Duration::ZERO,
        cycles: Some(0),
    };

    fn add(&mut self, from: Stamp, to: Stamp) {
        self.wall += to.at.duration_since(from.at);
        self.cycles = self.cycles.and_then(|sum| {
            let elapsed = to.cycles?.checked_sub(from.cycles?)?;
            sum.checked_add(elapsed)
        });
    }
}

#[derive(Clone, Copy)]
struct Totals {
    start: Stamp,
    files: usize,
    bytes: usize,
    scan: Cost,
    parse: Cost,
}

thread_local! {
    static ACTIVE: Cell<Option<Totals>> = const { Cell::new(None) };
}

// A failed compilation may unwind or stop after expansion. Always restore
// the previous scope on this thread, including across nested driver calls.
pub struct Scope(Option<Totals>, PhantomData<*const ()>);

impl Drop for Scope {
    fn drop(&mut self) {
        ACTIVE.set(self.0);
    }
}

pub fn begin(sess: &Session) -> Scope {
    let enabled = sess.opts.test
        && sess.opts.incremental.is_some()
        && std::env::var_os("SKYFORGE_MODULE_PROFILE").as_deref() == Some("1".as_ref());
    let counters = enabled.then(|| Totals {
        start: Stamp::now(),
        files: 0,
        bytes: 0,
        scan: Cost::ZERO,
        parse: Cost::ZERO,
    });
    Scope(ACTIVE.replace(counters), PhantomData)
}

impl Scope {
    pub fn finish(self) {
        let Some(t) = ACTIVE.get() else { return };
        let mut total = Cost::ZERO;
        total.add(t.start, Stamp::now());
        let (scan, parse, all, valid) = match (t.scan.cycles, t.parse.cycles, total.cycles) {
            (Some(s), Some(p), Some(a)) if s <= a && p <= a - s => (s, p, a, 1),
            _ => (0, 0, 0, 0),
        };
        eprintln!(
            "skyforge: measurements module_files={} module_bytes={} module_scan_us={} module_parse_us={} frontend_us={} module_scan_cycles={scan} module_parse_cycles={parse} frontend_cycles={all} module_cycles_valid={valid}",
            t.files,
            t.bytes,
            t.scan.wall.as_micros(),
            t.parse.wall.as_micros(),
            total.wall.as_micros(),
        );
    }
}

pub fn parse_file<'a, T>(
    psess: &'a ParseSess,
    path: &Path,
    strip_tokens: StripTokens,
    sp: Option<Span>,
    parse: impl FnOnce(&mut Parser<'a>) -> T,
) -> T {
    // Preserve the normal load, normalization, source map and diagnostics.
    let source = load_parser_source(psess, path, sp);
    let Some(mut t) = ACTIVE.get() else {
        let mut parser =
            unwrap_or_emit_fatal(new_parser_from_source_file(psess, source, strip_tokens));
        return parse(&mut parser);
    };
    t.files += 1;
    t.bytes += source.src.as_ref().map_or(0, |text| text.len());
    let start = Stamp::now();
    let mut parser = unwrap_or_emit_fatal(new_parser_from_source_file(psess, source, strip_tokens));
    let scanned = Stamp::now();
    let value = parse(&mut parser);
    let parsed = Stamp::now();
    t.scan.add(start, scanned);
    t.parse.add(scanned, parsed);
    ACTIVE.set(Some(t));
    value
}
