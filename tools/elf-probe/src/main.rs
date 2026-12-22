//! Hash the inputs of a disposable linker experiment. No write access is needed.
use std::collections::BTreeMap;
use std::fs::File;
use std::io::{self, BufRead, Read, Seek, SeekFrom, Write};
use std::path::Path;
use std::str;

type Result<T> = std::result::Result<T, Box<dyn std::error::Error>>;
const MIB: usize = 1024 * 1024;

fn digest(file: &mut impl Read, mut len: u64, buf: &mut [u8]) -> Result<blake3::Hash> {
    let mut hash = blake3::Hasher::new();
    while len != 0 {
        let n = len.min(buf.len() as u64) as usize;
        file.read_exact(&mut buf[..n])?;
        hash.update(&buf[..n]);
        len -= n as u64;
    }
    Ok(hash.finalize())
}

// LLD 23.1.5 GNU build IDs on the pinned x86-64 target are the first
// 20 bytes of BLAKE3 over concatenated 20-byte hashes of 1 MiB chunks.
// The caller supplies the image with a zero descriptor.
fn build_id(
    input: &mut (impl Read + Seek),
    len: u64,
    buf: &mut [u8],
    first: u64,
    reuse: &[u8],
) -> Result<Vec<u8>> {
    if len > 128 * MIB as u64
        || !reuse.len().is_multiple_of(20)
        || first.saturating_add((reuse.len() / 20) as u64) > len / MIB as u64
    {
        return Err("invalid cached chunk range".into());
    }
    let mut chunks = Vec::with_capacity(20 + 20 * len.div_ceil(MIB as u64) as usize);
    chunks.extend_from_slice(&[0; 20]);
    let mut offset = 0;
    while offset < len {
        if offset == first * MIB as u64 && !reuse.is_empty() {
            chunks.extend_from_slice(reuse);
            offset += (reuse.len() / 20 * MIB) as u64;
            input.seek(SeekFrom::Start(offset))?;
            continue;
        }
        let n = (len - offset).min(MIB as u64) as usize;
        input.read_exact(&mut buf[..n])?;
        chunks.extend_from_slice(&blake3::hash(&buf[..n]).as_bytes()[..20]);
        offset += n as u64;
    }
    let id = blake3::hash(&chunks[20..]);
    chunks[..20].copy_from_slice(&id.as_bytes()[..20]);
    Ok(chunks)
}

fn number(field: &[u8]) -> Result<u64> {
    let s = str::from_utf8(field)?.trim_end();
    if s.is_empty() || !s.bytes().all(|c| c.is_ascii_digit()) {
        return Err("invalid archive field".into());
    }
    Ok(s.parse()?)
}

// Accept only the ordinary GNU archives emitted for this benchmark.
// Never extract members or treat an archive's names as filesystem paths.
fn members(
    input: &mut (impl Read + Seek),
    selected: &mut BTreeMap<&str, Option<(u64, blake3::Hash)>>,
    buf: &mut [u8],
) -> Result<()> {
    let size = input.seek(SeekFrom::End(0))?;
    input.rewind()?;
    let mut magic = [0; 8];
    input.read_exact(&mut magic)?;
    if &magic != b"!<arch>\n" {
        return Err("expected regular archive".into());
    }
    let mut cursor = 8;
    let mut names = Vec::new();
    while cursor < size {
        let mut header = [0; 60];
        input.read_exact(&mut header)?;
        let len = number(&header[48..58])?;
        let next = cursor + 60 + len + (len & 1);
        if &header[58..] != b"\x60\n" || next > size {
            return Err("invalid member extent".into());
        }
        let field = str::from_utf8(&header[..16])?.trim_end();
        if field == "//" {
            if !names.is_empty() || len == 0 || len > MIB as u64 {
                return Err("unexpected GNU name table".into());
            }
            names.resize(len as usize, 0);
            input.read_exact(&mut names)?;
        } else if field != "/" {
            let name = if let Some(offset) = field.strip_prefix('/') {
                let offset = usize::try_from(number(offset.as_bytes())?)?;
                if offset > 0 && names.get(offset - 1) != Some(&b'\n') {
                    return Err("bad member name offset".into());
                }
                let bytes = names.get(offset..).ok_or("invalid GNU name")?;
                let end = bytes
                    .windows(2)
                    .position(|p| p == b"/\n")
                    .ok_or("unterminated name")?;
                str::from_utf8(&bytes[..end])?
            } else {
                field.strip_suffix('/').ok_or("unexpected short name")?
            };
            if let Some(slot) = selected.get_mut(name) {
                if slot.is_some() {
                    return Err("ambiguous member".into());
                }
                *slot = Some((len, digest(input, len, buf)?));
            }
        }
        input.seek(SeekFrom::Start(next))?;
        cursor = next;
    }
    if selected.values().any(Option::is_none) {
        return Err("missing selected member".into());
    }
    Ok(())
}

fn main() -> Result<()> {
    let mut buf = vec![0; MIB];
    if let Some(path) = std::env::args_os().nth(1) {
        let mut image = File::open(path)?;
        let len = image.metadata()?.len();
        let first = std::env::args()
            .nth(2)
            .ok_or("expected first chunk index")?
            .parse()?;
        let mut reuse = Vec::new();
        io::stdin().take(128 * 20 + 1).read_to_end(&mut reuse)?;
        io::stdout().write_all(&build_id(&mut image, len, &mut buf, first, &reuse)?)?;
        return Ok(());
    }
    for line in io::stdin().lock().lines() {
        let line = line?;
        let mut fields = line.split('\t');
        let path = Path::new(fields.next().unwrap());
        let mut selected = BTreeMap::new();
        for name in fields {
            if name.is_empty() || selected.insert(name, None).is_some() {
                return Err("empty or duplicate archive selection".into());
            }
        }
        let mut input = File::open(path)?;
        let meta = input.metadata()?;
        if !meta.is_file() || meta.len() > 512 * MIB as u64 {
            return Err("unexpected linker input".into());
        }
        if selected.is_empty() {
            println!(
                "{} {}",
                meta.len(),
                digest(&mut input, meta.len(), &mut buf)?
            );
        } else {
            members(&mut input, &mut selected, &mut buf)?;
            let mut root = blake3::Hasher::new();
            let mut total = 0;
            for (name, entry) in selected {
                let (len, hash) = entry.ok_or("missing member")?;
                total += len;
                root.update(name.as_bytes())
                    .update(&[0])
                    .update(hash.as_bytes());
            }
            println!("{} {}", total, root.finalize());
        }
    }
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::io::Cursor;

    fn member(archive: &mut Vec<u8>, name: &str, data: &[u8]) {
        writeln!(archive, "{name:<16}{:32}{:<10}\x60", "", data.len()).unwrap();
        archive.extend_from_slice(data);
        if data.len() % 2 == 1 {
            archive.push(b'\n');
        }
    }

    fn fetch(bytes: &[u8], name: &str) -> Result<blake3::Hash> {
        let mut selected = BTreeMap::from([(name, None)]);
        members(&mut Cursor::new(bytes), &mut selected, &mut [0; 2])?;
        Ok(selected[name].unwrap().1)
    }

    #[test]
    fn reads_only_unique_complete_members() {
        let mut bytes = b"!<arch>\n".to_vec();
        member(&mut bytes, "//", b"one long member name.o/\n");
        member(&mut bytes, "short.o/", b"xyz");
        member(&mut bytes, "/0", b"abcd");
        assert_eq!(
            fetch(&bytes, "one long member name.o").unwrap(),
            blake3::hash(b"abcd")
        );
        assert_eq!(fetch(&bytes, "short.o").unwrap(), blake3::hash(b"xyz"));
        assert!(fetch(&bytes, "missing.o").is_err());
        for i in 0..bytes.len() {
            assert!(fetch(&bytes[..i], "one long member name.o").is_err());
        }
        member(&mut bytes, "/0", b"abcd");
        assert!(fetch(&bytes, "one long member name.o").is_err());
        assert!(fetch(b"!<thin>\n", "name").is_err());
    }

    #[test]
    fn includes_partial_final_chunk_in_build_id() {
        let mut data = vec![1; 3 * MIB + 7];
        let mut buf = vec![0; MIB];
        let len = data.len() as u64;
        let expected: Vec<_> = data
            .chunks(MIB)
            .flat_map(|b| blake3::hash(b).as_bytes()[..20].to_vec())
            .collect();
        let baseline = build_id(&mut Cursor::new(&data), len, &mut buf, 0, &[]).unwrap();
        assert_eq!(&baseline[..20], &blake3::hash(&expected).as_bytes()[..20]);
        assert_eq!(&baseline[20..], expected);
        data[0] = 2;
        data[3 * MIB] = 3;
        let fresh = build_id(&mut Cursor::new(&data), len, &mut buf, 0, &[]).unwrap();
        let replay =
            build_id(&mut Cursor::new(&data), len, &mut buf, 1, &baseline[40..80]).unwrap();
        assert_ne!(fresh, baseline);
        assert_eq!(fresh, replay);
        for (first, reuse) in [
            (3, &baseline[20..40]),
            (1, &baseline[20..39]),
            (u64::MAX, &baseline[20..40]),
        ] {
            assert!(build_id(&mut Cursor::new(&data), len, &mut buf, first, reuse).is_err());
        }
        data.pop();
        assert!(build_id(&mut Cursor::new(&data), len, &mut buf, 0, &[]).is_err());
    }
}
