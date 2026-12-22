//! Gracefully drain idle sessions in the caller's private profile. No
//! process IDs, network messages, build requests or cache deletions.
use super::{heartbeat, plain_dir, root};
use std::{
    fs::{self, File},
    io,
    path::Path,
    thread,
    time::{Duration, Instant},
};

pub fn shutdown(reset: bool) -> io::Result<()> {
    let dir = root()?;
    let (closed, busy) = drain(&dir)?;
    println!("skyforge: closed {closed} idle sessions, skipped {busy} busy sessions");
    if reset {
        if busy != 0 {
            return Err(io::Error::other("cannot reset while a session is busy"));
        }
        #[cfg(windows)]
        {
            let reset = reset_links(&dir)?;
            println!("skyforge: reset {reset} saved link records");
        }
    }
    Ok(())
}

// MSVC's optional handoffs are the only session state that survives a
// clean shutdown. Never walk into a project or delete directory entries.
#[cfg(windows)]
fn reset_links(dir: &Path) -> io::Result<usize> {
    use crate::storage::{file_info, pin_directory};
    use std::io::Read;
    use std::os::windows::fs::{MetadataExt, OpenOptionsExt};

    // Match patches/rustc/journal.rs. The compiler consumes a record by
    // truncating it to its eight-byte header before attempting a warm link.
    const MAGIC: &[u8; 8] = b"SFLINK05";
    const FIXED: u64 = 8 + 56 + 32;
    const INPUT: u64 = 65;
    const OPEN_REPARSE_POINT: u32 = 0x0020_0000;
    let _base = pin_directory(
        dir.parent()
            .ok_or_else(|| io::Error::other("missing profile"))?,
    )?;
    let _sessions = pin_directory(dir)?;
    let mut records = Vec::new();
    for entry in fs::read_dir(dir)? {
        let entry = entry?;
        let name = entry.file_name();
        let Some(key) = name
            .to_str()
            .and_then(|n| n.strip_prefix("links-"))
            .and_then(|n| n.strip_suffix(".sfl"))
        else {
            continue;
        };
        if !matches!(key.as_bytes(), [b'0'..=b'7', b'0'..=b'9' | b'a'..=b'f']) {
            continue;
        }
        let meta = entry.metadata()?;
        if !meta.is_file() || meta.file_attributes() & 0x400 != 0 || meta.len() <= 8 {
            continue;
        }
        let mut file = File::options()
            .read(true)
            .write(true)
            .custom_flags(OPEN_REPARSE_POINT)
            .share_mode(0)
            .open(entry.path())?;
        let meta = file.metadata()?;
        let (_, len, _, links) = file_info(&file)?;
        if !meta.is_file()
            || meta.file_attributes() & 0x400 != 0
            || links != 1
            || !(FIXED + INPUT..=FIXED + 4096 * INPUT).contains(&len)
            || (len - FIXED) % INPUT != 0
        {
            continue;
        }
        let mut header = [0; 8];
        file.read_exact(&mut header)?;
        if &header == MAGIC {
            records.push(file);
        }
    }
    // Claim every recognized record first. A competing worker opening a
    // bucket for publication causes an error before this pass writes.
    for file in &records {
        file.set_len(MAGIC.len() as u64)?;
    }
    Ok(records.len())
}

fn session(name: &[u8]) -> bool {
    name.len() == 33
        && name[16] == b'-'
        && name[..16]
            .iter()
            .chain(&name[17..])
            .all(u8::is_ascii_hexdigit)
}

fn drain(root: &Path) -> io::Result<(usize, usize)> {
    let mut hosts = Vec::new();
    for entry in fs::read_dir(root)? {
        let entry = entry?;
        if session(entry.file_name().as_encoded_bytes())
            && entry.metadata().is_ok_and(|m| plain_dir(&m))
            && heartbeat::recent(&entry.path().join("alive"))
        {
            hosts.push(entry.path());
        }
    }

    // The preceding command can return just before its acknowledgement
    // wakes the host. Allow one short grace period across the whole batch.
    let started = Instant::now();
    let mut closing = Vec::new();
    while !hosts.is_empty() {
        let mut pending = Vec::new();
        for dir in hosts {
            if dir.join("idle").is_file() {
                // A hint only. The server still has to win the same atomic
                // ticket removal as on idle expiry. Never delete a request.
                match File::create_new(dir.join("shutdown")) {
                    Ok(_) => {}
                    Err(e) if e.kind() == io::ErrorKind::AlreadyExists => {}
                    Err(e) if e.kind() == io::ErrorKind::NotFound => continue,
                    Err(e) => return Err(e),
                }
                closing.push(dir);
            } else if dir.try_exists()? {
                pending.push(dir);
            }
        }
        hosts = pending;
        if hosts.is_empty() || started.elapsed() >= Duration::from_millis(100) {
            break;
        }
        thread::sleep(Duration::from_millis(4));
    }

    let closed = closing.len();
    while !closing.is_empty() {
        // Wait for the host's own cleanup, including the compiler and
        // linker handoff. A stale timestamp alone cannot prove completion.
        closing.retain(|dir| dir.try_exists().unwrap_or(true));
        if closing.is_empty() {
            break;
        }
        if started.elapsed() >= Duration::from_secs(15) {
            return Err(io::Error::new(
                io::ErrorKind::TimedOut,
                format!("{} sessions have not finished shutting down", closing.len()),
            ));
        }
        thread::sleep(Duration::from_millis(5));
    }
    Ok((closed, hosts.len()))
}
