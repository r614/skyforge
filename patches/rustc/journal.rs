//! An immutable name may always link its original bytes. Once a name
//! has ever carried different bytes, it requires a fresh private input
//! on *every* use. This remains true if an old EXE/ILK pair is restored.
//! Neither the receipt nor the launcher grants any compiler cache hits.
use super::blake3;
#[path = "receipt.rs"]
pub(super) mod receipt;
use std::{
    collections::{BTreeMap, btree_map::Entry},
    fs::File,
    io::{Read, Seek, SeekFrom, Write},
    path::Path,
    time::SystemTime,
};

const LIMIT: usize = 4096;
const PREFIX: usize = 16 + 8 + 32; // namespace, time bound and target
const INPUT: usize = 32 + 1 + 32; // original filename, changed bit and content
const MAX_BYTES: usize = PREFIX + LIMIT * INPUT + 32;
type Hash = [u8; 32];

pub(super) struct Journal {
    file: File,
    prefix: [u8; PREFIX],
    inputs: BTreeMap<Hash, Option<Hash>>,
    latest: u64,
    pub matched: usize,
}

// Canonicalize the reserved output directory once. No target-controlled
// path from a receipt is ever opened.
fn target(dir: &Path, id: &str) -> Option<Hash> {
    let mut hash = blake3::Hasher::new();
    hash.update(dir.canonicalize().ok()?.as_os_str().as_encoded_bytes());
    Some(
        *hash
            .update(&[0])
            .update(id.as_bytes())
            .finalize()
            .as_bytes(),
    )
}

// Match Windows case folding only for known ASCII spellings. Other
// inputs use content names. The key includes the complete temporary
// filename, so static objects and their assembly have separate entries.
pub(super) fn key(path: &Path) -> Option<Hash> {
    let mut bytes = path.file_name()?.as_encoded_bytes().to_vec();
    if !bytes.is_ascii() {
        return None;
    }
    bytes.make_ascii_lowercase();
    Some(*blake3::hash(&bytes).as_bytes())
}

fn nanos(t: SystemTime) -> Option<u64> {
    t.duration_since(SystemTime::UNIX_EPOCH)
        .ok()?
        .as_nanos()
        .try_into()
        .ok()
}

impl Journal {
    pub fn begin(dir: &Path, id: &str) -> Option<(Self, String)> {
        let mut file = receipt::claim()?;
        let scope = target(dir, id)?;
        let mut prior = Vec::new();
        Read::by_ref(&mut file)
            .take(MAX_BYTES as u64 + 1)
            .read_to_end(&mut prior)
            .ok()?;
        let mut prefix = [0; PREFIX];
        let mut inputs = BTreeMap::new();
        let mut latest = 0;
        if !prior.is_empty() {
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
            if body[24..PREFIX] == scope {
                prefix.copy_from_slice(&body[..PREFIX]);
                latest = u64::from_le_bytes(prefix[16..24].try_into().ok()?);
                for part in body[PREFIX..].chunks_exact(INPUT) {
                    let name = part[..32].try_into().ok()?;
                    let value = match part[32] {
                        0 => Some(part[33..].try_into().ok()?),
                        1 if part[33..] == [0; 32] => None,
                        _ => return None,
                    };
                    if inputs.insert(name, value).is_some() {
                        return None;
                    }
                }
            }
        }
        if inputs.is_empty() {
            prefix[..8].copy_from_slice(&receipt::nonce().to_le_bytes());
            prefix[8..16].copy_from_slice(&receipt::nonce().to_le_bytes());
            prefix[24..].copy_from_slice(&scope);
        }
        // A failed link or interrupted writer can only restart with
        // another namespace. Never issue the old one during publication.
        file.set_len(receipt::HEADER as u64).ok()?;
        file.seek(SeekFrom::Start(receipt::HEADER as u64)).ok()?;
        let tag = format!(
            "--j{:032x}",
            u128::from_le_bytes(prefix[..16].try_into().ok()?)
        );
        Some((
            Self {
                file,
                prefix,
                inputs,
                latest,
                matched: 0,
            },
            tag,
        ))
    }

    pub fn warm(&self) -> bool {
        !self.inputs.is_empty()
    }

    /// Preserve any name already sent to LINK in this namespace. Only
    /// inputs that once changed at that name need a new private copy.
    pub fn previous(&self, path: &Path) -> Option<bool> {
        self.inputs.get(&key(path)?).map(Option::is_none)
    }

    // A previous unmodified name may have held a different digest.
    // Never restore a cached timestamp once the contents have changed.
    pub fn reusable(&self, path: &Path, digest: &blake3::Hash) -> bool {
        let Some(key) = key(path) else { return false };
        match self.inputs.get(&key) {
            Some(previous) => previous.as_ref() == Some(digest.as_bytes()),
            None => self.inputs.len() < LIMIT,
        }
    }

    // A changed path must be newer than both the previous output
    // (checked by the caller) and all earlier uses of this namespace.
    // Equal or reversed clocks fall back to exact content names.
    pub fn stable(
        &mut self,
        path: &Path,
        digest: &blake3::Hash,
        modified: Option<SystemTime>,
        fresh: bool,
    ) -> bool {
        let Some(name) = key(path) else { return false };
        let Some(time) = modified.and_then(nanos) else {
            return false;
        };
        let has_room = self.inputs.len() < LIMIT;
        match self.inputs.entry(name) {
            Entry::Vacant(slot) => {
                if !has_room {
                    return false;
                }
                slot.insert(Some(*digest.as_bytes()));
            }
            Entry::Occupied(mut slot) => {
                if slot.get().as_ref() == Some(digest.as_bytes()) {
                    self.matched += 1;
                } else {
                    if !fresh || time <= self.latest {
                        return false;
                    }
                    slot.insert(None);
                }
            }
        }
        let limit = u64::from_le_bytes(self.prefix[16..24].try_into().unwrap()).max(time);
        self.prefix[16..24].copy_from_slice(&limit.to_le_bytes());
        true
    }

    pub fn commit(self) {
        let Self {
            mut file,
            mut prefix,
            inputs,
            ..
        } = self;
        if inputs.is_empty() {
            return;
        }
        let Some(now) = nanos(SystemTime::now()) else {
            return;
        };
        let limit = u64::from_le_bytes(prefix[16..24].try_into().unwrap()).max(now);
        prefix[16..24].copy_from_slice(&limit.to_le_bytes());
        let mut next = Vec::with_capacity(PREFIX + INPUT * inputs.len() + 32);
        next.extend_from_slice(&prefix);
        for (key, value) in inputs {
            next.extend_from_slice(&key);
            next.push(u8::from(value.is_none()));
            next.extend_from_slice(&value.unwrap_or([0; 32]));
        }
        next.extend_from_slice(blake3::hash(&next).as_bytes());
        let _ = file.write_all(&next);
    }
}
