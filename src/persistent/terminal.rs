//! One connection per test invocation. Cargo remains in charge of ordering,
//! flags, build script variables, runners, argfiles and fail-fast policy.
//! The short-lived client owns stdin, stdout, stderr and the console group.
#[cfg(unix)]
use std::os::unix::{ffi::OsStringExt, process::ExitStatusExt};
#[cfg(windows)]
use std::os::windows::ffi::OsStringExt;
use std::{
    ffi::OsString,
    fs::File,
    io::{self, Read, Write},
    net::{Ipv4Addr, SocketAddr, TcpStream},
    path::Path,
    process::Command,
    time::Duration,
};

#[derive(Default)]
pub(super) struct Output(Option<(File, File)>);

impl Output {
    pub(super) fn drain(&mut self, dir: &Path) -> io::Result<()> {
        if self.0.is_none() {
            self.0 = Some((File::open(dir.join("out"))?, File::open(dir.join("err"))?));
        }
        let (out, err) = self.0.as_mut().unwrap();
        io::copy(out, &mut io::stdout())?;
        io::stdout().flush()?;
        io::copy(err, &mut io::stderr())?;
        io::stderr().flush()
    }
}

fn word(reader: &mut impl Read) -> io::Result<u32> {
    let mut bytes = [0; 4];
    reader.read_exact(&mut bytes)?;
    Ok(u32::from_le_bytes(bytes))
}

fn field(input: &mut &[u8]) -> io::Result<OsString> {
    let size = word(input)? as usize;
    let (bytes, rest) = input
        .split_at_checked(size)
        .ok_or_else(|| io::Error::other("truncated test command"))?;
    *input = rest;
    #[cfg(unix)]
    return Ok(OsString::from_vec(bytes.to_vec()));
    #[cfg(windows)]
    {
        let words = bytes.chunks_exact(2);
        if !words.remainder().is_empty() {
            return Err(io::Error::other("invalid Windows test argument"));
        }
        Ok(OsString::from_wide(
            &words
                .map(|pair| u16::from_le_bytes([pair[0], pair[1]]))
                .collect::<Vec<_>>(),
        ))
    }
}

fn decode(mut input: &[u8]) -> io::Result<Command> {
    let mut cmd = Command::new(field(&mut input)?);
    let cwd = field(&mut input)?;
    if !cwd.is_empty() {
        cmd.current_dir(cwd);
    }
    while let Some((&tag, tail)) = input.split_first() {
        input = tail;
        let value = field(&mut input)?;
        match tag {
            b'a' => cmd.arg(value),
            b'e' => cmd.env(value, field(&mut input)?),
            b'r' => cmd.env_remove(value),
            _ => return Err(io::Error::other("invalid test command")),
        };
    }
    Ok(cmd)
}

pub(super) fn run(dir: &Path, output: &mut Output) -> io::Result<()> {
    let mut ticket = [0; 66];
    File::open(dir.join("terminal"))?.read_exact(&mut ticket)?;
    let port = u16::from_le_bytes([ticket[0], ticket[1]]);
    let addr = SocketAddr::from((Ipv4Addr::LOCALHOST, port));
    let timeout = Duration::from_secs(10);
    let mut stream = TcpStream::connect_timeout(&addr, timeout)?;
    stream.set_nodelay(true)?;
    stream.set_read_timeout(Some(timeout))?;
    stream.set_write_timeout(Some(timeout))?;
    stream.write_all(&ticket[2..34])?;
    let mut reply = [0; 32];
    stream.read_exact(&mut reply)?;
    if reply != ticket[34..] {
        return Err(io::Error::other("unrecognized test session"));
    }
    // The stream is never inherited by a test. If either participant goes
    // away, the other observes EOF. Never retry an ambiguous execution.
    stream.set_read_timeout(None)?;
    let mut frame = Vec::new();
    loop {
        let size = word(&mut stream)? as usize;
        if size == 0 {
            return Ok(());
        }
        if size > 32 * 1024 * 1024 {
            return Err(io::Error::other("oversize test command"));
        }
        frame.resize(size, 0);
        stream.read_exact(&mut frame)?;
        let mut cmd = decode(&frame)?;
        output.drain(dir)?;
        let mut result = [0; 5];
        let (tag, code) = match cmd.status() {
            #[cfg(unix)]
            Ok(status) => (b's', status.into_raw() as u32),
            #[cfg(windows)]
            Ok(status) => (b's', status.code().unwrap_or(1) as u32),
            Err(error) => (b'e', error.raw_os_error().unwrap_or(0) as u32),
        };
        result[0] = tag;
        result[1..].copy_from_slice(&code.to_le_bytes());
        stream.write_all(&result)?;
    }
}

#[test]
fn rejects_truncated_test_commands() {
    for frame in [&[][..], &[1, 0, 0, 0], &[0; 9], &[255; 12]] {
        assert!(decode(frame).is_err());
    }
}
