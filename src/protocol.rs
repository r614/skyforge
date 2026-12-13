//! Blocking socket leases shared by the wrapper and the optional rustc driver.
use std::{
    io::{self, Read, Write},
    net::TcpStream,
    time::Duration,
};

pub const MAGIC: &[u8; 4] = b"SKF1";
pub const WAIT: u8 = 1;
pub const GRANT: u8 = 2;
pub const HANDSHAKE: Duration = Duration::from_secs(3);

pub fn request(s: &mut TcpStream, op: u8, owner: u64, key: u64) -> io::Result<()> {
    let mut buf = [0u8; 21];
    buf[..4].copy_from_slice(MAGIC);
    buf[4] = op;
    buf[5..13].copy_from_slice(&owner.to_be_bytes());
    buf[13..].copy_from_slice(&key.to_be_bytes());
    s.write_all(&buf)?;
    let mut ack = [0; 4];
    s.read_exact(&mut ack)?;
    if &ack != MAGIC {
        return Err(io::Error::other("unexpected service on SKYFORGE_PORT"));
    }
    Ok(())
}

pub fn wait_for_grant(s: &mut TcpStream) -> io::Result<()> {
    let mut byte = [0];
    s.read_exact(&mut byte)?;
    if byte[0] == WAIT {
        s.set_read_timeout(None)?;
        s.read_exact(&mut byte)?;
        if byte[0] == GRANT {
            return Ok(());
        }
    }
    Err(io::Error::other("scheduler rejected job"))
}
