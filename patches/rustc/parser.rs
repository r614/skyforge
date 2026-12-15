//! Scoped to the thread parsing this crate. Other threads and nested
//! compilations default to the stock parser.
use rustc_session::Session;
use std::{cell::Cell, env};

#[derive(Clone, Copy, Default, PartialEq)]
pub(crate) enum Mode {
    #[default]
    Off,
    Cursor,
    Verify,
}

#[derive(Clone, Copy, Default)]
struct State {
    mode: Mode,
    trace: bool,
    statements: usize,
    expressions: usize,
    cursors: usize,
}

thread_local! {
    static STATE: Cell<State> = const { Cell::new(State {
        mode: Mode::Off, trace: false, statements: 0, expressions: 0, cursors: 0,
    }) };
}

#[inline]
pub(crate) fn mode() -> Mode {
    STATE.get().mode
}

#[inline]
pub(crate) fn record(statement: bool, count: usize) {
    let mut state = STATE.get();
    if state.trace {
        state.statements += usize::from(statement);
        state.expressions += usize::from(!statement);
        state.cursors += count;
        STATE.set(state);
    }
}

pub fn run<R>(sess: &Session, expand: impl FnOnce() -> R) -> R {
    struct Restore(State);
    impl Drop for Restore {
        fn drop(&mut self) {
            STATE.set(self.0);
        }
    }

    let mode = if sess.opts.test && sess.opts.incremental.is_some() {
        match env::var("SKYFORGE_PARSER").as_deref() {
            Ok("cursor") => Mode::Cursor,
            Ok("verify") => Mode::Verify,
            _ => Mode::Off,
        }
    } else {
        Mode::Off
    };
    let trace = mode != Mode::Off
        && (env::var_os("SKYFORGE_TRACE").is_some()
            || env::var_os("SKYFORGE_SESSION_TRACE").is_some());
    let _restore = Restore(STATE.replace(State {
        mode,
        trace,
        ..State::default()
    }));
    let output = expand();
    if trace {
        let state = STATE.get();
        let (avoided, verified) = if mode == Mode::Verify {
            (0, state.cursors)
        } else {
            (state.cursors, 0)
        };
        eprintln!(
            "skyforge: measurements parser_statements={} parser_expressions={} cursor_avoided={avoided} cursor_verified={verified}",
            state.statements, state.expressions,
        );
    }
    output
}
