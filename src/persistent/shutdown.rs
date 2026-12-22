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

pub fn shutdown() -> io::Result<()> {
    let (closed, busy) = drain(&root()?)?;
    println!("skyforge: closed {closed} idle sessions, skipped {busy} busy sessions");
    Ok(())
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
