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
    path::{Path, PathBuf},
    time::SystemTime,
};

const LIMIT: usize = 4096;
const PREFIX: usize = 16 + 8 + 32; // namespace, time bound and target
const INPUT: usize = 32 + 1 + 32; // original filename, changed bit and content
const MAX_BYTES: usize = PREFIX + LIMIT * INPUT + 32;
type Hash = [u8; 32];

pub(super) struct Journal {
    file: File,
    slot: usize,
    old_len: u64,
    prefix: [u8; PREFIX],
    inputs: BTreeMap<Hash, Option<Hash>>,
    latest: u64,
    pub matched: usize,
    pair: Option<PathBuf>,
}

// Bind each payload to the live receipt and the actual executable. Two
// targets can have the same crate name or the same Cargo suffix. No path
// derived from a receipt is ever opened.
fn target(dir: &Path, id: &str, name: &str, owner: &str) -> Option<Hash> {
    let mut hash = blake3::Hasher::new();
    hash.update(owner.as_bytes()).update(&[0]);
    hash.update(dir.canonicalize().ok()?.as_os_str().as_encoded_bytes());
    Some(
        *hash
            .update(&[0])
            .update(id.as_bytes())
            .update(&[0])
            .update(name.as_bytes())
            .finalize()
            .as_bytes(),
    )
}

// While a worker is alive its own last input record is authoritative.
// This is one small entry per process, never a retained EXE or an open
// target handle. A disk checksum by itself cannot authorize a restart.
struct Live {
    image: PathBuf,
    stamp: Hash,
    body: Hash,
    scope: Hash,
    slot: usize,
    count: u16,
}

static LIVE: std::sync::Mutex<Option<Live>> = std::sync::Mutex::new(None);

struct Outputs {
    files: [File; 2],
    sizes: [u64; 2],
    stamp: Hash,
}

// LastWriteTime can be restored after writing through the same file ID.
// Include the filesystem's independent change time in each live stamp.
// Query the same guarded handle. No file bytes or additional open required.
fn change_time(file: &File) -> Option<i64> {
    extern crate windows;
    use std::os::windows::io::AsRawHandle;
    use windows::Win32::{
        Foundation::HANDLE,
        Storage::FileSystem::{FILE_BASIC_INFO, FileBasicInfo, GetFileInformationByHandleEx},
    };
    let mut info = FILE_BASIC_INFO::default();
    // SAFETY: the file stays open through this synchronous call. The
    // buffer matches FileBasicInfo and is only used after success.
    unsafe {
        GetFileInformationByHandleEx(
            HANDLE(file.as_raw_handle()),
            FileBasicInfo,
            (&raw mut info).cast(),
            std::mem::size_of_val(&info) as u32,
        )
    }
    .ok()?;
    (info.ChangeTime > 0).then_some(info.ChangeTime)
}

impl Outputs {
    // Names come from rustc, never from the saved bytes. Reject a changed
    // file ID even for an otherwise identical copy with a restored mtime.
    fn stamp(exe: &Path) -> Option<Hash> {
        let trace = std::env::var_os("SKYFORGE_TRACE").is_some();
        let start = trace.then(std::time::Instant::now);
        // Reopening a freshly linked image for data can be expensive.
        // The live journal needs only file identity, size and timestamps.
        let read = trace && std::env::var("SKYFORGE_LINK_STAMP").as_deref() == Ok("read");
        let stamp = Self::open(exe, read)?.stamp;
        if let Some(start) = start {
            eprintln!(
                "skyforge: measurements link_stamp_us={} stamp_read={}",
                start.elapsed().as_micros(),
                u8::from(read)
            );
        }
        Some(stamp)
    }

    fn open(exe: &Path, read_data: bool) -> Option<Self> {
        use std::os::windows::fs::{MetadataExt, OpenOptionsExt};
        const FILE_READ_ATTRIBUTES: u32 = 0x80;
        const GENERIC_READ: u32 = 0x8000_0000;
        let open = |path: &Path| {
            File::options()
                .access_mode(if read_data {
                    GENERIC_READ
                } else {
                    FILE_READ_ATTRIBUTES
                })
                .share_mode(1)
                .custom_flags(0x0020_0000)
                .open(path)
                .ok()
        };
        let files = [open(exe)?, open(&exe.with_extension("ilk"))?];
        let mut sizes = [0; 2];
        let mut stamp = blake3::Hasher::new();
        for (file, size) in files.iter().zip(&mut sizes) {
            let meta = file.metadata().ok()?;
            *size = meta.len();
            if !meta.is_file() || *size == 0 || meta.file_attributes() & 0x400 != 0 {
                return None;
            }
            stamp
                .update(&meta.volume_serial_number()?.to_le_bytes())
                .update(&meta.file_index()?.to_le_bytes())
                .update(&meta.last_write_time().to_le_bytes())
                .update(&change_time(file)?.to_le_bytes())
                .update(&size.to_le_bytes());
        }
        Some(Self {
            files,
            sizes,
            stamp: *stamp.finalize().as_bytes(),
        })
    }

    // On normal worker exit and on a new host's first use, bind the input
    // history to *both* complete LINK outputs. A large pair can still use
    // its live receipt but never causes an unbounded scan at shutdown.
    fn seal(&mut self, body: &Hash) -> Option<Hash> {
        if self.sizes[0].checked_add(self.sizes[1])? > 16 << 20 {
            return None;
        }
        let mut hash = blake3::Hasher::new();
        hash.update(b"skyforge-link-seal-v3")
            .update(body)
            .update(&self.stamp);
        let mut buffer = [0u8; 32 * 1024];
        for (file, mut left) in self.files.iter_mut().zip(self.sizes) {
            while left != 0 {
                let n = left.min(buffer.len() as u64) as usize;
                file.read_exact(&mut buffer[..n]).ok()?;
                hash.update(&buffer[..n]);
                left -= n as u64;
            }
        }
        Some(*hash.finalize().as_bytes())
    }
}

// Only a new target or an exiting worker accesses the persistent store.
// Do not decode any path from stored data.
fn archive(scope: &Hash, create: bool) -> Option<File> {
    // Two choices let related targets coexist even on an index collision.
    // Prefer the matching record, then a vacant entry. A busy bucket is a
    // cache miss. Only a successful publication can evict another target.
    let mut empty = None;
    let mut victim = None;
    let base = scope[0] & 126;
    for index in [base, base + 1] {
        // Once a vacant position is claimed, inspect the other without
        // allocating a header-only file on the common first publication.
        let Some(mut file) = bucket(index, create && empty.is_none()) else {
            continue;
        };
        let start = file.stream_position().ok()?;
        let mut prefix = [0; PREFIX];
        let vacant = file.read_exact(&mut prefix).is_err();
        file.seek(SeekFrom::Start(start)).ok()?;
        if !vacant && prefix[24..] == *scope {
            return Some(file);
        }
        if create {
            if vacant {
                // Still check the other position for an existing match.
                // Reusing an empty first slot could leave a stale duplicate.
                empty.get_or_insert(file);
            } else {
                victim = Some(file);
            }
        }
    }
    empty.or(victim)
}

fn bucket(index: u8, create: bool) -> Option<File> {
    use std::os::windows::fs::{MetadataExt, OpenOptionsExt};
    const MAGIC: &[u8; 8] = b"SFLINK05";
    let home = PathBuf::from(std::env::var_os("LOCALAPPDATA")?);
    if !home.is_absolute() {
        return None;
    }
    let root = home.join(".skyforge");
    let _parent = receipt::guard(&root)?;
    let dir = root.join("sessions-v2");
    let _guard = receipt::guard(&dir)?;
    let path = dir.join(format!("links-{index:02x}.sfl"));
    // Open the final entry itself. Never modify a link, reparse point
    // or file outside the fixed format and size bounds.
    let mut options = File::options();
    options
        .read(true)
        .write(true)
        .share_mode(0)
        .custom_flags(0x0020_0000);
    let (mut file, new) = if create {
        match options.create_new(true).open(&path) {
            Ok(file) => (file, true),
            Err(e) if e.kind() == std::io::ErrorKind::AlreadyExists => {
                (options.create_new(false).open(&path).ok()?, false)
            }
            Err(_) => return None,
        }
    } else {
        (options.open(path).ok()?, false)
    };
    let meta = file.metadata().ok()?;
    if !meta.is_file()
        || meta.file_attributes() & 0x400 != 0
        || meta.number_of_links() != Some(1)
        || meta.len() > (MAGIC.len() + MAX_BYTES) as u64
    {
        return None;
    }
    if new {
        file.write_all(MAGIC).ok()?;
    } else {
        let mut header = [0; 8];
        file.read_exact(&mut header).ok()?;
        if &header != MAGIC {
            return None;
        }
    }
    Some(file)
}

fn restore(image: &Path, scope: &Hash) -> Option<Vec<u8>> {
    let mut file = archive(scope, false)?;
    let start = file.stream_position().ok()?;
    let size = (file.metadata().ok()?.len().checked_sub(start)?) as usize;
    if !(PREFIX + INPUT + 32..=MAX_BYTES).contains(&size) || (size - PREFIX - 32) % INPUT != 0 {
        return None;
    }
    let mut data = vec![0; size];
    file.read_exact(&mut data).ok()?;
    let (body, seal) = data.split_at(size - 32);
    if body[24..PREFIX] != *scope
        || Outputs::open(image, true)?.seal(blake3::hash(body).as_bytes())? != seal
    {
        return None;
    }
    // Consume this handoff before making any of its previous names visible.
    // A killed worker leaves a miss. Only clean retirement can republish.
    file.set_len(start).ok()?;
    data.truncate(size - 32);
    Some(data)
}

// The disposable receipt belongs to the Cargo host, which can outlive
// an individual compiler. Bind its existing 32-byte field to both outputs
// even for one-shot compilers. Only clean retirement produces a full seal.
fn active_checksum(body: &Hash, stamp: &Hash) -> Hash {
    *blake3::Hasher::new()
        .update(b"skyforge-active-link-v1")
        .update(body)
        .update(stamp)
        .finalize()
        .as_bytes()
}

fn verified(body: &[u8], sum: &[u8], image: Option<&Path>) -> bool {
    let digest = *blake3::hash(body).as_bytes();
    let Some(image) = image else {
        return sum == digest;
    };
    let live = LIVE.lock().unwrap().take();
    let Some(stamp) = Outputs::stamp(image) else {
        return false;
    };
    sum == active_checksum(&digest, &stamp)
        && live.is_none_or(|live| live.body == digest && live.image == image && live.stamp == stamp)
}

// A worker serves exactly one immutable Cargo command. Only that worker
// can promote its own last successful link. Reopen the receipt under the
// same nonblocking claim. A busy writer, a killed worker or a torn seal
// all cost one full link. Nothing here can authorize compiler cache hits.
pub(super) fn retire() -> Option<()> {
    let live = LIVE.lock().ok()?.take()?;
    let (mut file, _, counts) = receipt::claim()?;
    if counts[live.slot] != live.count {
        return None;
    }
    let size = PREFIX + INPUT * usize::from(live.count);
    file.seek(SeekFrom::Start(offset(live.slot))).ok()?;
    let mut data = vec![0; size + 32];
    file.read_exact(&mut data).ok()?;
    if blake3::hash(&data[..size]).as_bytes() != &live.body
        || data[size..] != active_checksum(&live.body, &live.stamp)
    {
        return None;
    }
    let mut outputs = Outputs::open(&live.image, true)?;
    if outputs.stamp != live.stamp {
        return None;
    }
    let seal = outputs.seal(&live.body)?;
    data[size..].copy_from_slice(&seal);
    let mut saved = archive(&live.scope, true)?;
    let start = saved.stream_position().ok()?;
    saved.set_len(start).ok()?;
    saved.write_all(&data).ok()?;
    // A worker may retire before its Cargo parent. Drop its live slot
    // only after completing the seal so a successor must verify both
    // outputs, even when the parent still owns the temporary receipt.
    receipt::publish(&mut file, live.slot, 0).ok()
}

// Fixed offsets prevent one target from relocating or truncating a
// neighbour's records. The first target costs exactly as much space as
// the single-target format. Never allocate or decode another target's map.
fn offset(slot: usize) -> u64 {
    (receipt::HEADER + slot * MAX_BYTES) as u64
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
    pub fn begin(dir: &Path, id: &str, name: &str) -> Option<(Self, String)> {
        // One non-blocking writer for the receipt and its bounded hardlink
        // pool. A competing compiler keeps rustc's ordinary temporary names.
        let (mut file, owner, counts) = receipt::claim()?;
        let resume = std::env::var("SKYFORGE_RESUME_LINK").as_deref() == Ok("1");
        // A durable scope uses the repeatable namespace, excluding the
        // ID of the fresh DELETE_ON_CLOSE file. claim() still checks it.
        let scope = target(dir, id, name, if resume { &owner[..32] } else { &owner })?;
        // The temporary-only slots path needs the same live validation.
        // Durable restore and publication still require explicit resume.
        let pair = if resume || std::env::var("SKYFORGE_BATCH_CGU").as_deref() == Ok("slots") {
            if name.is_empty() || !name.bytes().all(|b| b.is_ascii_alphanumeric() || b == b'_') {
                return None;
            }
            Some(dir.join(format!("{name}-{id}.exe")))
        } else {
            None
        };
        let mut slot = None;
        let mut old_len = file.metadata().ok()?.len();
        if old_len > offset(receipt::TARGETS) {
            return None;
        }
        let mut previous = None;
        let mut prefix = [0; PREFIX];
        let mut inputs = BTreeMap::new();
        let mut latest = 0;
        for (index, &count) in counts.iter().enumerate() {
            if count == 0 {
                continue;
            }
            let size = PREFIX + INPUT * usize::from(count) + 32;
            let end = offset(index) + size as u64;
            // An interrupted write to a *different*, unpublished region
            // can extend the file past this region. Ignore that tail.
            if size > MAX_BYTES || old_len < end || (old_len > end && old_len <= offset(index + 1))
            {
                return None;
            }
            if index != 0 {
                file.seek(SeekFrom::Start(offset(index))).ok()?;
            }
            let mut header = [0; PREFIX];
            file.read_exact(&mut header).ok()?;
            if header[24..] != scope {
                continue;
            }
            if slot.replace(index).is_some() {
                return None;
            }
            let mut prior = vec![0; size];
            prior[..PREFIX].copy_from_slice(&header);
            file.read_exact(&mut prior[PREFIX..]).ok()?;
            let (body, sum) = prior.split_at(prior.len() - 32);
            if !verified(body, sum, pair.as_deref()) {
                if pair.is_none() {
                    return None;
                }
                // A stale, missing or changed image, even one with the
                // same timestamp, must never authorize the old namespace.
                // The slot is invalidated below before issuing a new tag.
                continue;
            }
            prior.truncate(size - 32);
            previous = Some(prior);
        }
        if resume
            && slot.is_none()
            && counts.contains(&0)
            && let Some(image) = pair.as_deref()
        {
            previous = restore(image, &scope);
        }
        if let Some(body) = previous {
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
        let slot = if let Some(slot) = slot {
            // Invalidate only this target before exposing its namespace.
            // Failure or interruption forces a fresh nonce on its next use.
            receipt::publish(&mut file, slot, 0).ok()?;
            if counts.iter().filter(|&&count| count != 0).count() == 1 {
                old_len = receipt::HEADER as u64;
                file.set_len(old_len).ok()?;
            }
            slot
        } else {
            // Leave a full receipt untouched. Evicting a live namespace
            // would also consume more names in its shared object pool.
            counts.iter().position(|&count| count == 0)?
        };
        if inputs.is_empty() {
            prefix[..8].copy_from_slice(&receipt::nonce().to_le_bytes());
            prefix[8..16].copy_from_slice(&receipt::nonce().to_le_bytes());
            prefix[24..].copy_from_slice(&scope);
        }
        if std::env::var_os("SKYFORGE_TRACE").is_some() {
            eprintln!(
                "skyforge: measurements journal_slot={slot} journal_warm={} journal_crate={name}",
                u8::from(!inputs.is_empty())
            );
        }
        let tag = format!(
            "--j{:032x}",
            u128::from_le_bytes(prefix[..16].try_into().ok()?)
        );
        Some((
            Self {
                file,
                slot,
                old_len,
                prefix,
                inputs,
                latest,
                matched: 0,
                pair,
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
            slot,
            old_len,
            mut prefix,
            pair,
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
        let count = inputs.len() as u16;
        let mut next = Vec::with_capacity(PREFIX + INPUT * inputs.len() + 32);
        next.extend_from_slice(&prefix);
        for (key, value) in inputs {
            next.extend_from_slice(&key);
            next.push(u8::from(value.is_none()));
            next.extend_from_slice(&value.unwrap_or([0; 32]));
        }
        let body = *blake3::hash(&next).as_bytes();
        let output = if let Some(image) = pair {
            let Some(stamp) = Outputs::stamp(&image) else {
                return;
            };
            next.extend_from_slice(&active_checksum(&body, &stamp));
            Some((image, stamp))
        } else {
            next.extend_from_slice(&body);
            None
        };
        // The count remains zero until the entire payload and checksum
        // have been written. Trim only a failed write in this last region.
        let start = offset(slot);
        let end = start + next.len() as u64;
        if file.seek(SeekFrom::Start(start)).is_err()
            || file.write_all(&next).is_err()
            || (old_len > end && old_len <= offset(slot + 1) && file.set_len(end).is_err())
        {
            return;
        }
        if receipt::publish(&mut file, slot, count).is_ok()
            && let Some((image, stamp)) = output
            && std::env::var("SKYFORGE_RESUME_LINK").as_deref() == Ok("1")
        {
            *LIVE.lock().unwrap() = Some(Live {
                image,
                scope: prefix[24..].try_into().unwrap(),
                stamp,
                body,
                slot,
                count,
            });
        }
    }
}
