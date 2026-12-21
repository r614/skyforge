//! Coalesce only *overlapping* registry checks in a trusted Cargo home.
//! Every participant holds Cargo's registry read locks. Admission must close
//! before the first input is read. There is never a persistent success file.
use super::{Inputs, Kind, classify, kind};
use anyhow::{Result, ensure};
use blake3::{Hash, Hasher};
use same_file::Handle;
use std::fs::{self, File, TryLockError};
use std::io::{self, Read, Write};
use std::path::{Component, Path, PathBuf};
use std::time::{Duration, Instant};

#[path = "validation_driver.rs"]
mod driver;
pub(super) use driver::Pinned;

pub(super) struct Registry {
    inputs: Inputs,
    driver: Option<driver::Driver>,
    key: Hash,
    gate: PathBuf,
}

fn field(h: &mut Hasher, path: &Path) {
    let bytes = path.as_os_str().as_encoded_bytes();
    h.update(&(bytes.len() as u64).to_le_bytes());
    h.update(bytes);
}

impl Registry {
    pub(super) fn extract(
        home: &Path,
        local: &mut Inputs,
        minimum: usize,
        compiler: Option<(&Path, Hash)>,
    ) -> Option<Self> {
        // Only the pinned default sparse registry. Directory listings, globs,
        // configs and all workspace files remain private.
        let root = home.join("registry");
        let shared = |path: &Path| {
            let Ok(rel) = path.strip_prefix(&root) else {
                return false;
            };
            let mut parts = rel.components();
            matches!(parts.next(), Some(Component::Normal(p))
                if p == "index" || p == "src" || p == "cache")
                && matches!(parts.next(), Some(Component::Normal(p))
                    if p == "index.crates.io-1949cf8c6b5b557f")
                && parts.all(|p| matches!(p, Component::Normal(_)))
        };
        if !home.is_absolute()
            || local
                .files
                .keys()
                .filter(|p| shared(p))
                .take(minimum)
                .count()
                < minimum
        {
            return None;
        }
        let inputs = Inputs {
            files: local.files.extract_if(.., |path, _| shared(path)).collect(),
            entries: local
                .entries
                .extract_if(.., |path, _| shared(path))
                .collect(),
        };
        let mut h = Hasher::new_derive_key("Skyforge simultaneous sparse checks v1");
        h.update(include_bytes!("validation.rs"));
        h.update(include_bytes!("validation_batch.rs"));
        h.update(include_bytes!("validation_driver.rs"));
        let driver = compiler.and_then(|(path, hash)| driver::Driver::capture(path, hash, &mut h));
        for (path, expected) in &inputs.files {
            h.update(&[b'F', u8::from(expected.is_some())]);
            field(&mut h, path);
            if let Some(expected) = expected {
                h.update(expected.as_bytes());
            }
        }
        for (path, expected) in &inputs.entries {
            h.update(&[b'E', *expected as u8]);
            field(&mut h, path);
        }
        let key = h.finalize();
        let gate = home.join("skyforge").join(format!("check-{key}"));
        if std::env::var_os("SKYFORGE_TRACE").is_some() {
            eprintln!("skyforge: registry check_id={key}");
        }
        Some(Self {
            inputs,
            driver,
            key,
            gate,
        })
    }

    // Report whether this check covered the driver. Otherwise
    // Guard::check must perform its own independent content verification.
    pub(super) fn check(&self) -> Result<super::Checks> {
        // Open *before* admission. Even a peer arriving at the last instant
        // holds its guard before the leader starts hashing the shared handle.
        let pinned = match &self.driver {
            Some(driver) => match driver.pin() {
                Some(pin) => Some(pin),
                None => {
                    self.inputs.check()?;
                    return Ok(super::Checks::default());
                }
            },
            None => None,
        };
        let validate = || -> Result<()> {
            self.inputs.check()?;
            if let Some((file, expected)) = &pinned {
                ensure!(
                    super::compiler_digest(file)? == *expected,
                    "compiler contents changed"
                );
            }
            Ok(())
        };
        let (leader, peer) = match gate(&self.gate) {
            Ok(Gate::Leader(mut file)) => {
                validate()?;
                // Only readers already holding the unlinked file can see this.
                // Short writes or a crashed compiler leave no usable answer.
                let _ = file.as_file_mut().write_all(self.key.as_bytes());
                (true, false)
            }
            Ok(Gate::Peer(file)) if received(&file, self.key, &self.gate) => (false, true),
            _ => {
                validate()?;
                (false, false)
            }
        };
        Ok(super::Checks {
            leader,
            peer,
            driver: pinned.is_some(),
        })
    }
}

enum Gate {
    Leader(Handle),
    Peer(Handle),
}

fn same_empty(path: &Path, handle: &Handle) -> Result<bool> {
    Ok(kind(path)? == Kind::Empty && &Handle::from_path(path)? == handle)
}

fn gate(path: &Path) -> Result<Gate> {
    let dir = path.parent().unwrap();
    for p in dir.ancestors().skip(1) {
        ensure!(kind(p)? == Kind::Directory);
    }
    // Do not join across redirected registry roots. All paths must refer
    // to the same trusted local Cargo cache as the admission file.
    let registry = dir.parent().unwrap().join("registry");
    ensure!(kind(&registry)? == Kind::Directory);
    for group in ["index", "src", "cache"] {
        let base = registry.join(group);
        ensure!(kind(&base)? == Kind::Directory);
        ensure!(kind(&base.join("index.crates.io-1949cf8c6b5b557f"))? == Kind::Directory);
    }
    if let Err(e) = fs::create_dir(dir)
        && e.kind() != io::ErrorKind::AlreadyExists
    {
        return Err(e.into());
    }
    ensure!(kind(dir)? == Kind::Directory);
    if kind(path)? == Kind::Missing {
        // Lock before advertising so an unlocked, empty file always means
        // abandoned admission. Publish without replacing another leader.
        let temp = tempfile::NamedTempFile::new_in(dir)?;
        temp.as_file().try_lock()?;
        if let Ok(file) = temp.persist_noclobber(path) {
            let file = Handle::from_file(file)?;
            std::thread::sleep(Duration::from_millis(4));
            ensure!(same_empty(path, &file)?);
            fs::remove_file(path)?;
            return Ok(Gate::Leader(file));
        }
    }
    ensure!(kind(path)? == Kind::Empty);
    let handle = Handle::from_file(File::open(path)?)?;
    let file = handle.as_file();
    ensure!(classify(path, &file.metadata()?)? == Kind::Empty);
    match file.try_lock_shared() {
        Err(TryLockError::WouldBlock) => Ok(Gate::Peer(handle)),
        Err(err) => Err(err.into()),
        Ok(()) => {
            // Only reclaim this exact reservation, never a newer one.
            file.unlock()?;
            if file.try_lock().is_ok() && same_empty(path, &handle)? {
                let _ = fs::remove_file(path);
            }
            anyhow::bail!("no active registry validator")
        }
    }
}

fn received(handle: &Handle, key: Hash, path: &Path) -> bool {
    let mut file = handle.as_file();
    let start = Instant::now();
    loop {
        match file.try_lock_shared() {
            Ok(()) => {
                let closed = match Handle::from_path(path) {
                    Ok(current) => &current != handle,
                    Err(e) => e.kind() == io::ErrorKind::NotFound,
                };
                let mut bytes = [0; 32];
                return closed
                    && file.read_exact(&mut bytes).is_ok()
                    && &bytes == key.as_bytes()
                    && matches!(file.read(&mut [0]), Ok(0));
            }
            Err(TryLockError::WouldBlock) if start.elapsed() < Duration::from_millis(750) => {
                std::thread::sleep(Duration::from_millis(2));
            }
            Err(_) => return false,
        }
    }
}
