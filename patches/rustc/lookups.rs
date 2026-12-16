//! Bounded hints for a single CStore. Never cache a negative lookup.
#![forbid(unsafe_code)]

use rustc_hir::def_id::{DefId, DefPathHash, StableCrateId};
use rustc_session::Session;
use std::env;
use std::sync::OnceLock;
use std::sync::atomic::{
    AtomicBool, AtomicUsize,
    Ordering::{Acquire, Relaxed, Release},
};

const SLOTS: usize = 2048;
type Slot = OnceLock<(DefPathHash, DefId)>;

#[derive(PartialEq)]
enum Mode {
    Control,
    Verify,
    Reuse,
}

pub(crate) struct Policy {
    mode: Mode,
    entries: OnceLock<Box<[Slot]>>,
    trace: Option<Counts>,
}

impl Policy {
    pub(crate) fn new(sess: &Session) -> Option<Self> {
        if !sess.opts.test || sess.opts.incremental.is_none() {
            return None;
        }
        let mode = match env::var("SKYFORGE_LOOKUPS").as_deref() {
            Ok("control") => Mode::Control,
            Ok("verify") => Mode::Verify,
            Ok("reuse") => Mode::Reuse,
            _ => return None,
        };
        let trace = env::var_os("SKYFORGE_TRACE").is_some()
            || env::var_os("SKYFORGE_SESSION_TRACE").is_some();
        Some(Self {
            mode,
            entries: OnceLock::new(),
            trace: trace.then(Counts::default),
        })
    }

    #[inline]
    pub(crate) fn lookup(
        &self,
        hash: DefPathHash,
        id: StableCrateId,
        stock: impl FnOnce() -> Option<DefId>,
    ) -> Option<DefId> {
        if let Some(c) = &self.trace {
            c.calls.fetch_add(1, Relaxed);
        }
        if self.mode == Mode::Control || hash.stable_crate_id() != id {
            return stock();
        }

        // CStore rejects StableCrateId collisions and never overwrites
        // registered metadata. The folded bits only select a slot.
        let entries = self
            .entries
            .get_or_init(|| (0..SLOTS).map(|_| Slot::new()).collect());
        let bits = hash.local_hash().as_u64() ^ id.as_u64().rotate_left(23);
        let index = bits as usize & (SLOTS - 1);
        let slot = &entries[index];
        if let Some(&(key, value)) = slot.get() {
            if key != hash {
                return stock();
            }
            if self.mode == Mode::Verify {
                assert!(
                    stock() == Some(value),
                    "foreign DefId cache disagrees with rustc"
                );
            }
            if let Some(c) = &self.trace {
                c.hits.fetch_add(1, Relaxed);
                if self.mode == Mode::Verify {
                    c.verified.fetch_add(1, Relaxed);
                }
            }
            return Some(value);
        }

        // Compute outside the slot. A competing publisher is harmless.
        let value = stock()?;
        if slot.set((hash, value)).is_ok()
            && let Some(c) = &self.trace
        {
            c.fills.fetch_add(1, Relaxed);
        }
        Some(value)
    }

    pub(crate) fn import(
        &self,
        done: &AtomicBool,
        slots: usize,
        populated: impl FnOnce() -> bool,
        stock: impl FnOnce(),
    ) {
        if let Some(c) = &self.trace {
            c.imports.fetch_add(1, Relaxed);
            c.slots.fetch_add(slots, Relaxed);
        }
        if self.mode == Mode::Control {
            return stock();
        }
        if !done.load(Acquire) {
            // Other threads can still run the original loop. Publish only
            // after all of this CrateMetadata's file slots are initialized.
            stock();
            done.store(true, Release);
            return;
        }
        if self.mode == Mode::Verify {
            assert!(populated(), "incomplete foreign source map");
            stock();
        }
        if let Some(c) = &self.trace {
            c.repeats.fetch_add(1, Relaxed);
            c.saved.fetch_add(slots, Relaxed);
            if self.mode == Mode::Verify {
                c.checked.fetch_add(1, Relaxed);
            }
        }
    }
}

#[derive(Default)]
struct Counts {
    calls: AtomicUsize,
    fills: AtomicUsize,
    hits: AtomicUsize,
    verified: AtomicUsize,
    imports: AtomicUsize,
    slots: AtomicUsize,
    repeats: AtomicUsize,
    saved: AtomicUsize,
    checked: AtomicUsize,
}

impl Drop for Counts {
    fn drop(&mut self) {
        eprintln!(
            "skyforge: measurements defpath_calls={} defpath_fills={} defpath_hits={} defpath_verified={} \
             import_calls={} import_slots={} import_hits={} import_saved_slots={} import_verified={}",
            *self.calls.get_mut(),
            *self.fills.get_mut(),
            *self.hits.get_mut(),
            *self.verified.get_mut(),
            *self.imports.get_mut(),
            *self.slots.get_mut(),
            *self.repeats.get_mut(),
            *self.saved.get_mut(),
            *self.checked.get_mut(),
        );
    }
}
