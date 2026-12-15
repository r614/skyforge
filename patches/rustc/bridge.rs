//! Server-side tables for the pinned proc macro bridge. The client still
//! receives rustc's original handles and sends the unmodified wire format.
use super::handle::{Handle, OwnedStore};
use super::server::{MarkedTokenStream, Server};
use std::cell::Cell;
use std::env;
use std::ops::Index;
use std::sync::atomic::AtomicU32;

#[derive(Clone, Copy, Default)]
struct Policy {
    spans: bool,
    streams: bool,
    verify: bool,
    trace: bool,
}

#[derive(Clone, Copy, Default)]
struct Counts {
    runs: usize,
    spans: usize,
    span_reads: usize,
    streams: usize,
    stream_hits: usize,
    checked: usize,
}

thread_local! {
    static POLICY: Cell<Policy> = Cell::default();
    static COUNTS: Cell<Counts> = Cell::default();
}

impl Policy {
    #[inline]
    fn count(&self, update: impl FnOnce(&mut Counts)) {
        if self.trace {
            let mut counts = COUNTS.get();
            update(&mut counts);
            COUNTS.set(counts);
        }
    }
}

/// Scope the experiment to one expansion on the server thread. Nested
/// compilations restore the outer policy even on unwinding.
pub fn run<R>(eligible: bool, expand: impl FnOnce() -> R) -> R {
    struct Restore(Policy, Counts);
    impl Drop for Restore {
        fn drop(&mut self) {
            POLICY.set(self.0);
            COUNTS.set(self.1);
        }
    }

    let requested = if eligible { env::var("SKYFORGE_BRIDGE").ok() } else { None };
    let (spans, streams, verify) = match requested.as_deref() {
        Some("spans") => (true, false, false),
        Some("streams") => (false, true, false),
        Some("both") => (true, true, false),
        Some("verify") => (true, true, true),
        _ => (false, false, false),
    };
    let trace = (spans || streams)
        && (env::var_os("SKYFORGE_TRACE").is_some()
            || env::var_os("SKYFORGE_SESSION_TRACE").is_some());
    let policy = Policy { spans, streams, verify, trace };
    let _restore = Restore(POLICY.replace(policy), COUNTS.take());
    let output = expand();
    if trace {
        let Counts { runs, spans, span_reads, streams, stream_hits, checked } = COUNTS.get();
        eprintln!(
            "skyforge: measurements bridge_runs={runs} bridge_spans={spans} bridge_span_reads={span_reads} bridge_streams={streams} bridge_stream_hits={stream_hits} bridge_checked={checked}"
        );
    }
    output
}

// Span handles are interned and never taken. A contiguous prefix therefore
// needs neither a per-value key nor tombstones. A concurrent or nested
// expansion can claim intervening numbers. Stop growing at the first gap
// and use the tree for the rest, without ever allocating for that gap.
const MAX_SPANS: usize = 2048;

pub(super) struct Spans<T: 'static> {
    policy: Policy,
    first: Option<Handle>,
    prefix: Vec<T>,
    tree: OwnedStore<T>,
}

impl<T: Copy + Eq> Spans<T> {
    pub(super) fn new(counter: &'static AtomicU32) -> Self {
        Self {
            policy: POLICY.get(),
            first: None,
            prefix: Vec::new(),
            tree: OwnedStore::new(counter),
        }
    }

    #[inline]
    fn offset(&self, h: Handle) -> Option<usize> {
        h.get().checked_sub(self.first?.get()).map(|i| i as usize)
    }

    pub(super) fn alloc(&mut self, x: T) -> Handle {
        if !self.policy.spans && self.first.is_none() {
            return self.tree.alloc(x);
        }
        let h = self.tree.fresh();
        self.first.get_or_insert(h);
        let offset = self.offset(h);
        if self.policy.spans && self.prefix.len() < MAX_SPANS && offset == Some(self.prefix.len()) {
            self.prefix.push(x);
            self.policy.count(|c| c.spans += 1);
            if self.policy.verify {
                self.tree.insert(h, x);
            }
        } else {
            self.policy.spans = false;
            assert!(offset.is_none_or(|i| i >= self.prefix.len()));
            self.tree.insert(h, x);
        }
        h
    }

    pub(super) fn copy(&self, h: Handle) -> T {
        if let Some(i) = self.offset(h)
            && let Some(&value) = self.prefix.get(i)
        {
            if self.policy.verify {
                assert!(self.tree[h] == value);
            }
            self.policy.count(|c| {
                c.span_reads += 1;
                c.checked += usize::from(self.policy.verify);
            });
            return value;
        }
        self.tree[h]
    }
}

// Streams are consumed as well as borrowed. Store a few recent handles
// directly. Collisions spill the older live value to the original tree.
// Compare the full handle on every access, including after a take.
const SLOTS: usize = 4;

pub(super) struct Streams<S: Server> {
    policy: Policy,
    last: Option<Handle>,
    slots: [Option<(Handle, MarkedTokenStream<S>)>; SLOTS],
    tree: OwnedStore<MarkedTokenStream<S>>,
}

impl<S: Server> Streams<S> {
    pub(super) fn new(counter: &'static AtomicU32) -> Self {
        let policy = POLICY.get();
        policy.count(|c| c.runs += 1);
        Self {
            policy,
            last: None,
            slots: [const { None }; SLOTS],
            tree: OwnedStore::new(counter),
        }
    }

    pub(super) fn alloc(&mut self, x: MarkedTokenStream<S>) -> Handle {
        if !self.policy.streams {
            return self.tree.alloc(x);
        }
        let h = self.tree.fresh();
        // Even if the compiler recovers from a global counter overflow,
        // preserve the tree's duplicate-key checks.
        if self.last.is_some_and(|last| h <= last) {
            self.policy.streams = false;
            for slot in &mut self.slots {
                if let Some((key, value)) = slot.take()
                    && !self.policy.verify
                {
                    self.tree.insert(key, value);
                }
            }
            self.tree.insert(h, x);
            return h;
        }
        self.last = Some(h);
        if self.policy.verify {
            // The token stream clone shares its Arc. A take drops this
            // reference before returning the original to the compiler.
            self.tree.insert(h, x.clone());
        }
        let slot = &mut self.slots[h.get() as usize % SLOTS];
        if let Some((old, value)) = slot.replace((h, x))
            && !self.policy.verify
        {
            self.tree.insert(old, value);
        }
        self.policy.count(|c| c.streams += 1);
        h
    }

    #[inline]
    fn hit(&self) {
        self.policy.count(|c| {
            c.stream_hits += 1;
            c.checked += usize::from(self.policy.verify);
        });
    }

    pub(super) fn take(&mut self, h: Handle) -> MarkedTokenStream<S> {
        let slot = &mut self.slots[h.get() as usize % SLOTS];
        if slot.as_ref().is_some_and(|(key, _)| *key == h) {
            let (_, value) = slot.take().unwrap();
            if self.policy.verify {
                assert!(self.tree.take(h).value == value.value);
            }
            self.hit();
            return value;
        }
        self.tree.take(h)
    }
}

impl<S: Server> Index<Handle> for Streams<S> {
    type Output = MarkedTokenStream<S>;

    fn index(&self, h: Handle) -> &Self::Output {
        if let Some((key, value)) = &self.slots[h.get() as usize % SLOTS]
            && *key == h
        {
            if self.policy.verify {
                assert!(self.tree[h].value == value.value);
            }
            self.hit();
            return value;
        }
        &self.tree[h]
    }
}
