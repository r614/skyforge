// Cheap framing checks shared with the isolated 1.100.1 driver.
// The decoder trusts the absolute query footer offset and asserts on
// a tag mismatch. This does not authenticate the payload or its indices.
use std::io::{self, Read, Seek, SeekFrom};

pub fn valid(mut input: impl Read + Seek, start: u64, query: bool) -> io::Result<bool> {
    const END: &[u8] = b"rust-end-file";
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
    let mut position = [0; 8];
    let Some(limit) = end.checked_sub(position.len() as u64) else {
        return Ok(false);
    };
    input.seek(SeekFrom::Start(limit))?;
    input.read_exact(&mut position)?;
    let footer = u64::from_le_bytes(position);
    if footer < start || footer >= limit.saturating_sub(TAG.len() as u64) {
        return Ok(false);
    }
    input.seek(SeekFrom::Start(footer))?;
    let mut tag = [0; TAG.len()];
    input.read_exact(&mut tag)?;
    Ok(tag == TAG)
}
