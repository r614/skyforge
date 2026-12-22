//! Cargo's path_args uses the workspace root as rustc's cwd, even when
//! the selected package is deeper. A workspace below the checkout root
//! needs a relative path back to Cargo's private target directory.
use std::{
    ffi::OsStr,
    fs,
    path::{Component, Path, PathBuf},
};

fn plain(path: &Path) -> Option<fs::Metadata> {
    let meta = path.symlink_metadata().ok()?;
    #[cfg(windows)]
    {
        use std::os::windows::fs::MetadataExt;
        if meta.file_attributes() & 0x400 != 0 {
            return None;
        }
    }
    (!meta.is_symlink()).then_some(meta)
}

fn directory(path: &Path) -> bool {
    plain(path).is_some_and(|m| m.is_dir())
}

// Cargo 1.100.1 has both the legacy deps directory and a distinct output
// directory per compilation unit. Only accept the exact two layouts.
pub(super) fn profile(out: &Path) -> Option<&Path> {
    if out.ends_with("deps") {
        return out.parent();
    }
    if !out.ends_with("out") {
        return None;
    }
    let unit = out.parent()?;
    let hash = unit.file_name()?.to_str()?;
    let package = unit.parent()?;
    let name = package.file_name()?.to_str()?;
    let build = package.parent()?;
    if !build.ends_with("build")
        || name.is_empty()
        || !name
            .bytes()
            .all(|c| c.is_ascii_alphanumeric() || matches!(c, b'-' | b'_'))
        || hash.len() != 16
        || !hash
            .bytes()
            .all(|b| b.is_ascii_digit() || (b'a'..=b'f').contains(&b))
    {
        return None;
    }
    build.parent()
}

pub(super) fn output(
    root: &Path,
    cwd: &Path,
    package: &Path,
    output: &OsStr,
    incremental: &OsStr,
) -> Option<PathBuf> {
    let workspace = cwd.strip_prefix(root).ok()?;
    let out = Path::new(output);
    let profile = profile(out)?;
    let target = out.strip_prefix(root).ok()?;
    let incr = Path::new(incremental.to_str()?.strip_prefix("incremental=")?);
    if !root.is_absolute()
        || root.parent().is_none()
        || workspace.as_os_str().is_empty()
        || workspace.starts_with("target")
        || !package.starts_with(cwd)
        || package.components().any(|c| c == Component::ParentDir)
        || target
            .components()
            .any(|c| !matches!(c, Component::Normal(_)))
        || incr != profile.join("incremental")
    {
        return None;
    }

    // Only the pinned Cargo patch emits and verifies this owner marker.
    // A copied target with the wrong owner gets a different, unprefixed leaf.
    if !matches!(profile.file_name()?.to_str()?, "debug" | "release") {
        return None;
    }
    let mut leaf = profile.parent()?;
    if leaf.ends_with("frontend-v1") {
        leaf = leaf.parent()?;
    }
    let hash = leaf.file_name()?.to_str()?.strip_prefix("s-")?;
    let parent = leaf.parent()?;
    if hash.len() != 32
        || !hash
            .bytes()
            .all(|b| b.is_ascii_digit() || (b'a'..=b'f').contains(&b))
        || !matches!(
            parent.file_name()?.to_str()?,
            "skyforge-session"
                | "skyforge-session-split"
                | "skyforge-session-cgu"
                | "skyforge-session-split-cgu"
                | "skyforge-dev"
        )
        || parent.parent()? != root.join("target/skyforge")
    {
        return None;
    }

    // Reject both redirected branches, including junctions. Never accept
    // a parent step from a caller. Only synthesize one per verified level.
    if !package.ancestors().all(directory)
        || !out.ancestors().take_while(|p| *p != root).all(directory)
        || !directory(incr)
        || !plain(&cwd.join("Cargo.toml"))?.is_file()
        || (cwd != package && !plain(&package.join("Cargo.toml"))?.is_file())
    {
        return None;
    }
    let marker = plain(&leaf.join(".skyforge-owner"))?;
    if !marker.is_file() || marker.len() != 32 {
        return None;
    }
    let mut relative: PathBuf = workspace.iter().map(|_| "..").collect();
    relative.push(target);
    Some(relative)
}
