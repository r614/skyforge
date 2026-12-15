//! Defer an inner parser cursor clone until the late token-capture check.
//! A single existing outer snapshot lives here while its callback runs.
//! Independent parsers and pre-attribute captures keep their own snapshots.
use std::cell::RefCell;
use std::ops::Range;
use std::sync::atomic::{AtomicU32, Ordering::Relaxed};

use super::{
    Capturing, CollectPos, ForceCollect, Mode, Parser, Spacing, Start, Token, TokenCursor,
};
use crate::skyforge;

const WINDOW: u32 = 128;

struct Slot {
    active: Option<(u32, CollectPos)>,
    keys: Range<u32>,
}

thread_local! {
    static SLOT: RefCell<Slot> = const { RefCell::new(Slot { active: None, keys: 0..0 }) };
}

impl Slot {
    fn open(&mut self, parser: &Parser<'_>) -> Option<u32> {
        if self.active.is_some() {
            return None;
        }
        // Rewinding a parser snapshot also restores its key. Never reuse
        // a key, even after unwinding, or when a clone moves across threads.
        // Reserve in batches to keep atomics off the per-capture path.
        if self.keys.is_empty() {
            static NEXT: AtomicU32 = AtomicU32::new(1);
            const BATCH: u32 = 1024;
            let first = NEXT
                .try_update(Relaxed, Relaxed, |n| n.checked_add(BATCH))
                .ok()?;
            self.keys = first..first + BATCH;
        }
        let key = self.keys.next()?;
        self.active = Some((key, parser.collect_pos()));
        Some(key)
    }

    fn distance(&self, key: u32, pos: u32) -> Option<u32> {
        let (active, saved) = self.active.as_ref()?;
        let steps = pos.checked_sub(saved.start_pos)?;
        (key == *active && steps <= WINDOW).then_some(steps)
    }
}

// A nested capture never replaces an active slot. The owner clears it
// on early return, parse error or panic as well as on successful capture.
pub(super) struct Owner;

impl Drop for Owner {
    fn drop(&mut self) {
        SLOT.with_borrow_mut(|slot| slot.active = None);
    }
}

pub(super) enum Position {
    Ready(Option<CollectPos>),
    Root(Owner),
    Deferred(u32, u32, (Token, Spacing)),
    Check(u32, CollectPos),
}

// During capture, parse_token_tree cannot use bump_to_end. Every advance
// of the token cursor is exactly one Parser::bump, including skips over
// invisible delimiters. Splitting a token uses bump_with instead, changing
// only the parser's current token. Keep that token separately, as rustc does.
fn replay(key: u32, pos: u32) -> (TokenCursor, u32) {
    let (mut cursor, steps) = SLOT.with_borrow(|slot| {
        let steps = slot.distance(key, pos).expect("inactive parser cursor");
        (
            slot.active.as_ref().unwrap().1.cursor_snapshot.clone(),
            steps,
        )
    });
    for _ in 0..steps {
        cursor.next_and_bump();
    }
    (cursor, steps)
}

impl Position {
    #[inline]
    pub(super) fn begin(
        parser: &mut Parser<'_>,
        start: Option<&Start>,
        force: ForceCollect,
    ) -> Self {
        if let Some(start) = start {
            return Self::Ready(parser.post_attr_pos(start));
        }
        let mode = skyforge::mode();
        if !matches!(mode, Mode::Lazy | Mode::LazyVerify) || parser.capture_cfg {
            return Self::Ready(Some(parser.collect_pos()));
        }

        let key = parser.capture_state.lazy_anchor;
        let pos = parser.num_bump_calls;
        if key == 0 {
            if let Some(key) = SLOT.with_borrow_mut(|slot| slot.open(parser)) {
                parser.capture_state.lazy_anchor = key;
                return Self::Root(Owner);
            }
        } else if force == ForceCollect::No
            && matches!(parser.capture_state.capturing, Capturing::Yes)
            && SLOT.with_borrow(|slot| slot.distance(key, pos).is_some())
        {
            if mode.verifying() {
                return Self::Check(key, parser.collect_pos());
            }
            return Self::Deferred(key, pos, (parser.token, parser.token_spacing));
        }
        Self::Ready(Some(parser.collect_pos()))
    }

    #[inline]
    pub(super) fn after_parse(&mut self, parser: &mut Parser<'_>) {
        match self {
            Self::Root(_) => parser.capture_state.lazy_anchor = 0,
            Self::Check(key, original) => {
                let (mut cursor, _) = replay(*key, original.start_pos);
                let expected = &mut original.cursor_snapshot;
                // The pending stream takes start_token first. At most one
                // extra token is captured for a trailing separator or split.
                // Check all potentially consumed tokens even if the late
                // predicate will discard this cursor, plus one lookahead.
                assert_eq!(cursor.depth(), expected.depth());
                assert_eq!(
                    cursor.parent_delim_and_span(),
                    expected.parent_delim_and_span()
                );
                for _ in 0..=parser.num_bump_calls.saturating_sub(original.start_pos) {
                    assert_eq!(cursor.next_and_bump(), expected.next_and_bump());
                }
                *self = Self::Deferred(*key, original.start_pos, original.start_token);
                skyforge::attempt();
            }
            Self::Deferred(..) => skyforge::attempt(),
            Self::Ready(_) => {}
        }
    }

    #[inline]
    pub(super) fn materialize(self) -> Option<CollectPos> {
        match self {
            Self::Ready(pos) => pos,
            Self::Root(_owner) => SLOT.with_borrow_mut(|slot| Some(slot.active.take().unwrap().1)),
            Self::Deferred(key, start_pos, start_token) => {
                let (cursor_snapshot, steps) = replay(key, start_pos);
                skyforge::replay(steps);
                Some(CollectPos {
                    start_token,
                    cursor_snapshot,
                    start_pos,
                })
            }
            Self::Check(..) => unreachable!("cursor verification must precede capture"),
        }
    }
}
