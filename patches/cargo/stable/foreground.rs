//! Cargo still selects, orders and reports tests. The requesting process
//! owns the terminal and launches each child, including rustdoc.
use anyhow::{Result, ensure};
use cargo_util::ProcessBuilder;
use std::ffi::OsStr;
use std::fs;
use std::io::{self, Read, Write};
use std::net::{Ipv4Addr, TcpListener, TcpStream};
#[cfg(unix)]
use std::os::unix::{ffi::OsStrExt, process::ExitStatusExt};
#[cfg(windows)]
use std::os::windows::{ffi::OsStrExt, process::ExitStatusExt};
use std::path::PathBuf;
use std::process::{Command, ExitStatus};
use std::time::{Duration, Instant};

pub(crate) struct Terminal(TcpStream);

pub(crate) fn connect() -> Result<Option<Terminal>> {
    if super::since().is_none()
        || std::env::args_os().nth(3).as_deref() != Some(OsStr::new("--skyforge-foreground"))
    {
        return Ok(None);
    }
    let dir = PathBuf::from(
        std::env::var_os("SKYFORGE_INTERNAL_READY")
            .ok_or_else(|| anyhow::anyhow!("missing terminal directory"))?,
    );
    // Publish a single-use capability in the private session directory.
    // No test arguments or environment values go into the ticket.
    let listener = TcpListener::bind((Ipv4Addr::LOCALHOST, 0))?;
    listener.set_nonblocking(true)?;
    let tokens: [u8; 64] = rand::random();
    let temp = dir.join("connecting");
    let ticket = dir.join("terminal");
    {
        let mut file = fs::File::create_new(&temp)?;
        file.write_all(&listener.local_addr()?.port().to_le_bytes())?;
        file.write_all(&tokens)?;
    }
    fs::rename(temp, &ticket)?;
    let start = Instant::now();
    loop {
        ensure!(
            start.elapsed() < Duration::from_secs(10),
            "test client disconnected"
        );
        let (mut stream, _) = match listener.accept() {
            Ok(connection) => connection,
            Err(e) if e.kind() == io::ErrorKind::WouldBlock => {
                std::thread::sleep(Duration::from_millis(1));
                continue;
            }
            Err(e) => return Err(e.into()),
        };
        stream.set_nonblocking(false)?;
        stream.set_nodelay(true)?;
        stream.set_read_timeout(Some(Duration::from_secs(1)))?;
        stream.set_write_timeout(Some(Duration::from_secs(10)))?;
        let mut reply = [0; 32];
        if stream.read_exact(&mut reply).is_err() || reply != tokens[..32] {
            continue;
        }
        fs::remove_file(ticket)?;
        stream.write_all(&tokens[32..])?;
        // Test duration is unbounded. Closing the client closes the stream.
        stream.set_read_timeout(None)?;
        return Ok(Some(Terminal(stream)));
    }
}

pub(crate) fn execute(cmd: &ProcessBuilder, terminal: Option<&mut Terminal>) -> Result<()> {
    match terminal {
        Some(terminal) => cmd.exec_with(|command| terminal.run(command)),
        None => cmd.exec(),
    }
}

fn field(buf: &mut Vec<u8>, value: &OsStr) -> io::Result<()> {
    #[cfg(unix)]
    let bytes = value.as_bytes();
    #[cfg(windows)]
    let bytes = value
        .encode_wide()
        .flat_map(u16::to_le_bytes)
        .collect::<Vec<_>>();
    let size = u32::try_from(bytes.len()).map_err(io::Error::other)?;
    buf.extend_from_slice(&size.to_le_bytes());
    buf.extend_from_slice(&bytes);
    Ok(())
}

impl Terminal {
    fn run(&mut self, cmd: &Command) -> io::Result<ExitStatus> {
        io::stdout().flush()?;
        io::stderr().flush()?;
        let mut frame = Vec::new();
        field(&mut frame, cmd.get_program())?;
        field(
            &mut frame,
            cmd.get_current_dir()
                .map(|p| p.as_os_str())
                .unwrap_or_default(),
        )?;
        for arg in cmd.get_args() {
            frame.push(b'a');
            field(&mut frame, arg)?;
        }
        // Only send Cargo's overrides. Inherited values stay on the client.
        for (key, value) in cmd.get_envs() {
            frame.push(if value.is_some() { b'e' } else { b'r' });
            field(&mut frame, key)?;
            if let Some(value) = value {
                field(&mut frame, value)?;
            }
        }
        let len = u32::try_from(frame.len()).map_err(io::Error::other)?;
        self.0.write_all(&len.to_le_bytes())?;
        self.0.write_all(&frame)?;
        let mut result = [0; 5];
        self.0.read_exact(&mut result)?;
        let code = u32::from_le_bytes(result[1..].try_into().unwrap());
        match result[0] {
            b's' => Ok(ExitStatus::from_raw(code as _)),
            b'e' if code != 0 => Err(io::Error::from_raw_os_error(code as i32)),
            _ => Err(io::Error::other("test client could not start the process")),
        }
    }
}

impl Drop for Terminal {
    fn drop(&mut self) {
        let _ = self.0.write_all(&0u32.to_le_bytes());
    }
}
