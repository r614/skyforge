//! Per-expansion state for the isolated driver. Never retain a syntax tree
//! or a token stream across compiler invocations.
use rustc_ast::tokenstream::TokenStream;
use rustc_session::Session;
use std::env;

#[derive(Default)]
pub(crate) struct Expansion {
    leaves: bool,
    pub(crate) tokens: bool,
    pub(crate) verify: bool,
    walks: usize,
    empty: usize,
    streams: usize,
    trees: usize,
}

impl Expansion {
    pub(crate) fn new(sess: &Session) -> Self {
        if !sess.opts.test || sess.opts.incremental.is_none() {
            return Self::default();
        }
        let (leaves, tokens, verify) = match env::var("SKYFORGE_EXPANSION").as_deref() {
            Ok("leaves") => (true, false, false),
            Ok("tokens") => (false, true, false),
            Ok("both") => (true, true, false),
            Ok("verify") => (true, true, true),
            _ => return Self::default(),
        };
        Self {
            leaves,
            tokens,
            verify,
            ..Self::default()
        }
    }

    #[inline]
    pub(crate) fn skip(&mut self, leaf: bool) -> bool {
        if !self.leaves && !self.tokens {
            return false;
        }
        self.walks += 1;
        self.empty += usize::from(leaf);
        leaf && self.leaves && !self.verify
    }

    // The left operand of the first concatenation is empty, so no token
    // can glue across this boundary. Later appends still use rustc's
    // normal gluing and Arc::make_mut for shared backing storage.
    pub(crate) fn first(&mut self, streams: &mut impl Iterator<Item = TokenStream>) -> TokenStream {
        let Some(stream) = streams.find(|s| !s.is_empty()) else {
            return TokenStream::default();
        };
        if self.verify {
            let mut expected = TokenStream::default();
            expected.push_stream_with_gluing(stream.clone());
            assert_eq!(expected, stream);
        }
        self.streams += 1;
        self.trees += stream.len();
        stream
    }

    pub(crate) fn report(&self) {
        if (self.leaves || self.tokens)
            && (env::var_os("SKYFORGE_TRACE").is_some()
                || env::var_os("SKYFORGE_SESSION_TRACE").is_some())
        {
            let saved = if self.leaves && !self.verify {
                self.empty
            } else {
                0
            };
            let checked = if self.verify { self.empty } else { 0 };
            let verified = if self.verify { self.streams } else { 0 };
            eprintln!(
                "skyforge: measurements expansion_walks={} expansion_leaves={} expansion_saved={saved} expansion_checked={checked} token_streams={} token_trees={} token_checked={verified}",
                self.walks, self.empty, self.streams, self.trees,
            );
        }
    }
}
