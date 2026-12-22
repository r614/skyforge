//! Borrow one existing heavy-phase slot during part of a warm compile.
//! The whole-job permit stays live. Never hold one phase slot while
//! requesting another, including on the link-only and custom backend paths.
use std::{any::Any, net::TcpStream, time::Instant};

#[derive(Clone, Copy, PartialEq)]
#[repr(u8)]
pub(super) enum Phase {
    Expansion = 1,
    Analysis = 2,
    Backend = 3,
}

pub(super) fn select(config: &super::Config) -> Option<Phase> {
    let phase = match std::env::var("SKYFORGE_PHASE_LIMIT").as_deref() {
        Ok("expansion") => Phase::Expansion,
        Ok("analysis") => Phase::Analysis,
        Ok("backend") => Phase::Backend,
        _ => return None,
    };
    if config.opts.unstable_opts.link_only || super::warm_backend_cap(config).is_none() {
        return None;
    }
    Some(phase)
}

pub(super) struct Slot {
    socket: TcpStream,
    phase: Phase,
    started: Instant,
    waited: u128,
}

impl Slot {
    pub(super) fn acquire(phase: Phase, link: Option<&str>) -> Option<Self> {
        let begin = Instant::now();
        let socket = super::acquire_link(link, 0)?;
        let started = Instant::now();
        Some(Self {
            socket,
            phase,
            started,
            waited: started.duration_since(begin).as_micros(),
        })
    }

    pub(super) fn expanded(slot: &mut Option<Slot>) {
        if slot.as_ref().is_some_and(|s| s.phase == Phase::Expansion) {
            slot.take();
        }
    }
}

impl Drop for Slot {
    fn drop(&mut self) {
        let held = self.started.elapsed().as_micros();
        let _ = self.socket.shutdown(std::net::Shutdown::Both);
        // The stream also closes on failed compilation or unwinding.
        if !std::thread::panicking() {
            use std::io::Write;
            let _ = writeln!(
                std::io::stderr(),
                "skyforge: measurements limited_phase={} phase_wait_us={} phase_hold_us={}",
                self.phase as u8,
                self.waited,
                held
            );
        }
    }
}

// Keep the permit with the opaque compiler work until join returns. This
// requires no thread-local state or additional synchronization.
struct Limited(Box<dyn Any>, Slot);

pub(super) fn attach(work: Box<dyn Any>, slot: Option<Slot>) -> Box<dyn Any> {
    match slot {
        Some(slot) => Box::new(Limited(work, slot)),
        None => work,
    }
}

pub(super) fn split(w: Box<dyn Any>) -> (Box<dyn Any>, Option<Slot>) {
    match w.downcast::<Limited>() {
        Ok(inner) => (inner.0, Some(inner.1)),
        Err(work) => (work, None),
    }
}
