//! Routing hints only. Rustc validates all incremental inputs independently.
use super::{fs, Path};
use std::{
    collections::BTreeSet,
    env,
    io::{Read, Write},
    path::PathBuf,
};

const NAME: &str = ".skyforge-input-v1";
const COUNT: usize = 64;

pub(super) struct Sketch(BTreeSet<u64>);

pub(super) fn current() -> Option<Sketch> {
    // Cargo supplies a single crate entry. Avoid directory scans, response
    // file expansion, stdin and paths outside the current project.
    let mut paths = env::args_os().skip(1).map(PathBuf::from).filter(|p| {
        p.extension().is_some_and(|e| e == "rs") && !p.to_string_lossy().starts_with('-')
    });
    let source = paths.next()?;
    if paths.next().is_some()
        || !source.symlink_metadata().ok()?.is_file()
        || !source
            .canonicalize()
            .ok()?
            .starts_with(env::current_dir().ok()?.canonicalize().ok()?)
    {
        return None;
    }
    let mut bytes = Vec::new();
    fs::File::open(source)
        .ok()?
        .take(65536)
        .read_to_end(&mut bytes)
        .ok()?;
    Sketch::new(&bytes)
}

impl Sketch {
    // Bottom-k hashes tolerate inserted lines without shifting later samples.
    pub(super) fn new(bytes: &[u8]) -> Option<Self> {
        let mut hashes = BTreeSet::new();
        for line in bytes.split(|b| *b == b'\n').filter(|line| !line.is_empty()) {
            hashes.insert(crate::fingerprint(line));
            if hashes.len() > COUNT {
                hashes.pop_last();
            }
        }
        (!hashes.is_empty()).then_some(Self(hashes))
    }

    pub(super) fn save(&self, dir: &Path) {
        let bytes: Vec<_> = self.0.iter().flat_map(|n| n.to_le_bytes()).collect();
        if let Ok(mut file) = fs::File::create_new(dir.join(NAME)) {
            let _ = file.write_all(&bytes);
        }
    }

    fn score(&self, dir: &Path) -> Option<(usize, usize)> {
        let path = dir.join(NAME);
        let meta = path.symlink_metadata().ok()?;
        if !meta.is_file()
            || meta.len() == 0
            || meta.len() > (8 * COUNT) as u64
            || meta.len() % 8 != 0
        {
            return None;
        }
        let mut bytes = vec![0; meta.len() as usize];
        fs::File::open(path).ok()?.read_exact(&mut bytes).ok()?;
        let other: BTreeSet<_> = bytes
            .chunks_exact(8)
            .map(|b| u64::from_le_bytes(b.try_into().unwrap()))
            .collect();
        let common = self.0.intersection(&other).count();
        Some((common, self.0.len() + other.len() - common))
    }
}

pub(super) fn prefer_previous(base: &Path, previous: &Path, sample: Option<Sketch>) -> bool {
    let Some(input) = sample else { return false };
    match (input.score(base), input.score(previous)) {
        (Some((a, b)), Some((c, d))) => c * b > a * d,
        _ => false,
    }
}
