//! A procedural macro can read stdin or print arbitrary bytes. Keep the
//! entire worker protocol off all three streams for these test binaries.
//! Only use a host-owned, unique directory under the private session root.
use super::{Channel, Worker};
use anyhow::{Result, bail, ensure};
use cargo_util::ProcessBuilder;
use std::ffi::OsString;
use std::fs::{self, File};
use std::io::{self, BufRead, BufReader, Seek};
use std::process::{Child, Stdio};
use std::time::{Duration, Instant};
use tempfile::TempDir;

#[path = "../../../src/persistent/watch.rs"]
mod watch;

pub(super) struct Capture {
    out: File,
    err: File,
    dir: TempDir,
}

// Preserve the exact flags in the worker identity. Target features
// and the CPU selection do not change the worker transport. Leave
// arbitrary backend options and extra inputs to ordinary compilation.
pub(super) fn supported_flags(flags: &[String]) -> bool {
    let mut flags = flags.iter().map(String::as_str);
    while let Some(flag) = flags.next() {
        let codegen = match flag {
            "-C" => flags.next(),
            other => other.strip_prefix("-C"),
        };
        if !codegen
            .is_some_and(|v| v.starts_with("target-feature=") || v.starts_with("target-cpu="))
        {
            return false;
        }
    }
    true
}

pub(super) fn spawn(cmd: &ProcessBuilder) -> io::Result<Worker> {
    let root = std::env::var_os("SKYFORGE_INTERNAL_READY")
        .filter(|path| cmd.get_env("SKYFORGE_INTERNAL_READY").as_ref() == Some(path))
        .ok_or_else(|| io::Error::other("missing private session"))?;
    let dir = tempfile::Builder::new().prefix("test-").tempdir_in(root)?;
    let mut arg = OsString::from("--skyforge-test-worker-v1=");
    arg.push(dir.path().file_name().unwrap());
    let mut worker = cmd.clone();
    let args = std::iter::once(arg.as_os_str())
        .chain(cmd.get_args().map(OsString::as_os_str))
        .collect::<Vec<_>>();
    worker.args_replace(&args);
    let stream = |leaf: &str| -> io::Result<(File, File)> {
        let path = dir.path().join(leaf);
        let reader = File::options()
            .read(true)
            .write(true)
            .create_new(true)
            .open(&path)?;
        Ok((reader, File::options().append(true).open(&path)?))
    };
    let (out, stdout) = stream("out")?;
    let (err, stderr) = stream("err")?;
    let mut changes = watch::Watch::new(dir.path());
    let mut child = worker
        .build_command()
        .stdin(Stdio::null())
        .stdout(stdout)
        .stderr(stderr)
        .spawn()?;
    // A mismatched compiler cannot accidentally receive a compilation.
    // No ticket exists until this handshake has succeeded.
    let start = Instant::now();
    let idle = dir.path().join("idle");
    while !idle.is_file() {
        if !matches!(child.try_wait(), Ok(None)) || start.elapsed() > Duration::from_secs(10) {
            let _ = child.kill();
            let _ = child.wait();
            return Err(io::Error::other("compiler does not support captured tests"));
        }
        changes.wait(Duration::from_millis(100));
    }
    Ok(Worker {
        child,
        channel: Channel::Capture(Capture { out, err, dir }),
        busy: false,
    })
}

fn deliver(file: &mut File, callback: &mut dyn FnMut(&str) -> Result<()>) -> Result<()> {
    let mut reader = BufReader::new(&mut *file);
    let mut line = Vec::new();
    while reader.read_until(b'\n', &mut line)? != 0 {
        if line.last() == Some(&b'\n') {
            line.pop();
            if line.last() == Some(&b'\r') {
                line.pop();
            }
        }
        callback(&String::from_utf8_lossy(&line))?;
        line.clear();
    }
    // The child uses append handles and is idle or has exited.
    file.set_len(0)?;
    file.rewind()?;
    Ok(())
}

impl Capture {
    pub(super) fn stop(&self) {
        let _ = File::create_new(self.dir.path().join("stop"));
    }

    pub(super) fn run(
        &mut self,
        child: &mut Child,
        stdout: &mut dyn FnMut(&str) -> Result<()>,
        stderr: &mut dyn FnMut(&str) -> Result<()>,
    ) -> Result<u8> {
        let dir = self.dir.path();
        let mut changes = watch::Watch::new(dir);
        let idle = dir.join("idle");
        let retire = dir.join("retire");
        let failed = dir.join("failed");
        // Only expiration before dispatch permits a fresh invocation.
        if fs::rename(&idle, dir.join("request")).is_err() {
            return Ok(2);
        }
        let mut exited = false;
        let result = loop {
            if idle.is_file() {
                break 0;
            }
            if retire.is_file() {
                break 3;
            }
            if failed.is_file() {
                break 1;
            }
            if exited {
                deliver(&mut self.out, stdout)?;
                deliver(&mut self.err, stderr)?;
                bail!("test compiler exited before returning a result");
            }
            // Recheck the actual marker once after observing process exit.
            exited = child.try_wait()?.is_some();
            if !exited {
                changes.wait(Duration::from_millis(100));
            }
        };
        if result != 0 {
            ensure!(
                child.wait()?.success(),
                "test compiler did not retire cleanly"
            );
        }
        deliver(&mut self.out, stdout)?;
        deliver(&mut self.err, stderr)?;
        Ok(result)
    }
}
