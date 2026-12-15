//! Evidence for keeping a stable LINK path across consecutive edits.
//! The record names only the last successful link in this live session.
//! It is never used for LLVM selection or to skip an input comparison.
use super::{blake3, native_hash};
#[path = "receipt.rs"]
mod receipt;
use std::{
    fs::File,
    io::{Read, Seek, SeekFrom, Write},
    path::{Path, PathBuf},
};

const LIMIT: usize = 4096;
const PREFIX: usize = 8 + 32; // epoch and output fingerprint
const INPUT: usize = 32 + 1; // native hash and kind of path actually used
const MAX_BYTES: usize = PREFIX + LIMIT * INPUT + 32;

// Include the actual contents of both files. Size, time and file ID
// cannot rule out an in-place restore of a previous executable and ILK.
fn image(exe: &Path) -> Option<blake3::Hash> {
    let path = exe.canonicalize().ok()?;
    let (_exe, code) = native_hash(exe, "", "exe").ok()?;
    let (_ilk, database) = native_hash(&exe.with_extension("ilk"), "", "ilk").ok()?;
    let mut hash = blake3::Hasher::new();
    hash.update(path.as_os_str().as_encoded_bytes());
    hash.update(code.as_bytes()).update(database.as_bytes());
    Some(hash.finalize())
}

pub(super) struct Journal {
    file: File,
    previous: Vec<u8>,
    next: Vec<u8>,
    output: Option<PathBuf>,
    pub matched: usize,
}

impl Journal {
    pub fn begin() -> Option<(Self, String)> {
        let mut file = receipt::claim()?;
        let mut prior = Vec::new();
        Read::by_ref(&mut file)
            .take(MAX_BYTES as u64 + 1)
            .read_to_end(&mut prior)
            .ok()?;
        let epoch = if prior.is_empty() {
            receipt::nonce().to_le_bytes()
        } else {
            if prior.len() > MAX_BYTES
                || prior.len() < PREFIX + INPUT + 32
                || (prior.len() - PREFIX - 32) % INPUT != 0
            {
                return None;
            }
            let (body, sum) = prior.split_at(prior.len() - 32);
            if blake3::hash(body).as_bytes() != sum {
                return None;
            }
            prior.truncate(prior.len() - 32);
            if prior[PREFIX..].chunks_exact(INPUT).any(|part| part[32] > 1) {
                return None;
            }
            prior[..8].try_into().ok()?
        };
        // No interrupted or failed command can leave the previous record
        // valid. The next compiler then starts with a fresh namespace.
        file.set_len(receipt::HEADER as u64).ok()?;
        file.seek(SeekFrom::Start(receipt::HEADER as u64)).ok()?;
        let tag = format!("--j{:016x}", u64::from_le_bytes(epoch));
        let mut next = epoch.to_vec();
        next.resize(PREFIX, 0);
        Some((
            Self {
                file,
                previous: prior,
                next,
                output: None,
                matched: 0,
            },
            tag,
        ))
    }

    // If the target changed, use only content names this time. With no
    // published receipt the following link gets an entirely new epoch.
    pub fn bind(&mut self, exe: &Path) {
        if self.previous.is_empty()
            || image(exe).is_some_and(|h| h.as_bytes() == &self.previous[8..PREFIX])
        {
            self.output = Some(exe.to_owned());
        }
    }

    // Compare in the actual module order. A reorder is conservatively a
    // miss. Hashes include both the CGU name and the exact input bytes.
    pub fn stable(&mut self, digest: &blake3::Hash, new: bool) -> bool {
        let at = self.next.len();
        if self.output.is_none() || at >= PREFIX + INPUT * LIMIT {
            self.output = None;
            return false;
        }
        let same = self.previous.get(at..at + 32) == Some(digest.as_bytes().as_slice());
        // After a reversion the last link used a digest alias. Retain
        // that alias until this input changes again.
        let stable = if same {
            self.previous[at + 32] == 0
        } else {
            self.previous.is_empty() || new
        };
        self.next.extend_from_slice(digest.as_bytes());
        self.next.push(u8::from(!stable));
        self.matched += usize::from(same && stable);
        stable
    }

    pub fn commit(mut self) {
        if self.next.len() > PREFIX
            && let Some(hash) = self.output.as_deref().and_then(image)
        {
            self.next[8..PREFIX].copy_from_slice(hash.as_bytes());
            self.next
                .extend_from_slice(blake3::hash(&self.next).as_bytes());
            let _ = self.file.write_all(&self.next);
        }
    }
}
