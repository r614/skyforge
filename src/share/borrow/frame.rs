// Cheap framing checks shared with the isolated 1.100.1 driver.
// The decoder trusts the absolute query footer offset and asserts on
// a tag mismatch. This does not authenticate the payload or its indices.
use std::io::{self, Read, Seek, SeekFrom};

const END: &[u8] = b"rust-end-file";

// The graph decoder sizes its allocations using three untrusted counts
// before reading a single node. Bound them using the pinned encoding.
pub fn graph(mut input: impl Read + Seek, start: u64) -> io::Result<bool> {
    let mut counts = [[0; 8]; 3];
    let limit = input.seek(SeekFrom::End(-((24 + END.len()) as i64)))?;
    let Some(bytes) = limit.checked_sub(start).and_then(|n| n.checked_sub(8)) else {
        return Ok(false);
    };
    for value in &mut counts {
        input.read_exact(value)?;
    }
    let mut marker = [0; END.len()];
    input.read_exact(&mut marker)?;
    let [slots, nodes, edges] = counts.map(u64::from_le_bytes);
    // Hash64 precedes the body. Each node has a 38-byte header, every
    // edge takes at least one byte and indices are reserved 256 at a time.
    // Unused indices are possible after parallel compilation.
    Ok(marker == END
        && slots <= u64::from(u32::MAX)
        && nodes <= slots
        && slots <= nodes * 256
        && edges <= bytes
        && nodes * 38 <= bytes - edges)
}

pub fn valid(mut input: impl Read + Seek, start: u64, query: bool) -> io::Result<bool> {
    let end = input.seek(SeekFrom::End(-(END.len() as i64)))?;
    let mut marker = [0; END.len()];
    input.read_exact(&mut marker)?;
    if end <= start || marker != END {
        return Ok(false);
    }
    if !query {
        return Ok(true);
    }

    // TAG_FILE_FOOTER in rustc_middle::query::on_disk_cache, encoded as
    // unsigned LEB128. The final offset itself is a fixed little-endian u64.
    const TAG: &[u8] = b"\xee\xff\x83\xf6\xfe\x9f\xb0\xf7\xff\x81\xbb\xff\x8f\xd8\xfb\xff\xc0\x01";
    let Some(limit) = end.checked_sub(8) else {
        return Ok(false);
    };
    // Read the variable-width length with the offset in one seek.
    if limit <= start.saturating_add(TAG.len() as u64) {
        return Ok(false);
    }
    input.seek(SeekFrom::Start(limit - 10))?;
    let mut tail = [0; 10];
    let mut position = [0; 8];
    input.read_exact(&mut tail)?;
    input.read_exact(&mut position)?;
    let footer = u64::from_le_bytes(position);
    if footer < start || footer >= limit - TAG.len() as u64 || !length_matches(limit - footer, tail)
    {
        return Ok(false);
    }
    input.seek(SeekFrom::Start(footer))?;
    let mut tag = [0; TAG.len()];
    input.read_exact(&mut tag)?;
    Ok(tag == TAG)
}

// encode_tagged appends the size of its tag and value as a canonical
// unsigned LEB128. There is at most one width for which size + width
// is the distance from the tag to the fixed offset.
fn length_matches(distance: u64, tail: [u8; 10]) -> bool {
    for width in 1..=tail.len() {
        let Some(mut size) = distance.checked_sub(width as u64) else {
            return false;
        };
        if ((64 - size.leading_zeros()) as usize).div_ceil(7) != width {
            continue;
        }
        for &byte in &tail[tail.len() - width..] {
            let low = size as u8 & 0x7f;
            size >>= 7;
            if byte != low | (u8::from(size != 0) << 7) {
                return false;
            }
        }
        return true;
    }
    false
}

#[cfg(test)]
#[test]
fn graph_counts_allow_sparse_indices_but_require_room_for_the_edges() {
    fn accepts(counts: [u64; 3]) -> bool {
        let mut file = vec![0; 8 + 2 * 38 + 7];
        file.extend(counts.into_iter().flat_map(u64::to_le_bytes));
        file.extend(END);
        graph(io::Cursor::new(file), 0).unwrap()
    }
    assert!(accepts([257, 2, 7]));
    assert!(!accepts([257, 2, 8]));
    assert!(!accepts([1, 2, 0]));
    assert!(!accepts([513, 2, 0]));
    assert!(!accepts([u64::MAX; 3]));
}

#[cfg(test)]
#[test]
fn footer_lengths_follow_canonical_leb128_widths() {
    for (size, encoded) in [
        (127, &[0x7f][..]),
        (128, &[0x80, 1]),
        (16383, &[0xff, 0x7f]),
        (16384, &[0x80, 0x80, 1]),
        (
            1 << 63,
            &[0x80, 0x80, 0x80, 0x80, 0x80, 0x80, 0x80, 0x80, 0x80, 1],
        ),
    ] {
        let mut tail = [0x80; 10];
        tail[10 - encoded.len()..].copy_from_slice(encoded);
        let distance = size + encoded.len() as u64;
        assert!(length_matches(distance, tail));
        tail[9] ^= 1;
        assert!(!length_matches(distance, tail));
    }
    assert!(!length_matches(129, [0; 10]));
}
