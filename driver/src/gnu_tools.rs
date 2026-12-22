//! GCC collect2 can search every PATH entry twice for the optional gnm
//! and gstrip names. Opt in to the host's /usr/bin tools without changing
//! the environment of rustc, Cargo, build scripts, or the resulting test.
use rustc_interface::interface::Config;
use std::{
    env, fs,
    os::unix::fs::{symlink, DirBuilderExt, MetadataExt},
    path::{Path, PathBuf},
};

const TOOLS: [&str; 2] = ["nm", "strip"];

pub struct Prefix(PathBuf);

fn system_gcc() -> Option<()> {
    let system = Path::new("/usr/bin");
    // Respect a wrapper earlier on PATH. Only opt in for a host where
    // cc really is the system gcc, with both native GNU utilities.
    let gcc = system.join("gcc").canonicalize().ok()?;
    let path = env::var_os("PATH")?;
    let cc = env::split_paths(&path)
        .map(|p| p.join("cc"))
        .find(|p| p.is_file())?;
    if !cc.is_absolute()
        || cc.canonicalize().ok()? != gcc
        || !gcc.starts_with(system)
        || !gcc.file_name()?.to_str()?.contains("gcc")
        || ["COMPILER_PATH", "GCC_EXEC_PREFIX", "SKYFORGE_MOLD"]
            .iter()
            .any(|key| env::var_os(key).is_some())
    {
        return None;
    }
    for name in TOOLS {
        let p = system.join(name).canonicalize().ok()?;
        let meta = p.metadata().ok()?;
        if !p.starts_with(system)
            || !meta.is_file()
            || meta.uid() != 0
            || meta.mode() & 0o022 != 0
            || meta.mode() & 0o111 == 0
        {
            return None;
        }
    }
    Some(())
}

impl Prefix {
    pub fn configure(config: &mut Config, trace: bool) -> Option<Self> {
        if env::var_os("SKYFORGE_GNU_TOOLS").as_deref() != Some("1".as_ref()) {
            return None;
        }
        system_gcc()?;
        // -B can also participate in the search for start files and
        // libraries. Use an exclusive directory in a sticky system tmp,
        // never a project-provided directory. Do not reuse a stale one.
        let parent = Path::new("/tmp");
        let meta = parent.symlink_metadata().ok()?;
        if !meta.is_dir() || meta.uid() != 0 || meta.mode() & 0o1000 == 0 {
            return None;
        }
        let path = parent.join(format!("skyforge-cc-{}", std::process::id()));
        fs::DirBuilder::new().mode(0o700).create(&path).ok()?;
        let prefix = Self(path);
        for name in TOOLS {
            symlink(
                Path::new("/usr/bin").join(name),
                prefix.0.join(format!("g{name}")),
            )
            .ok()?;
        }
        config
            .opts
            .cg
            .link_args
            .push(format!("-B{}/", prefix.0.display()));
        if trace {
            eprintln!("skyforge: gnu_tools=1");
        }
        Some(prefix)
    }
}

impl Drop for Prefix {
    fn drop(&mut self) {
        for name in TOOLS {
            let path = self.0.join(format!("g{name}"));
            if path.read_link().as_deref().ok() == Some(Path::new("/usr/bin").join(name).as_path())
            {
                let _ = fs::remove_file(path);
            }
        }
        let _ = fs::remove_dir(&self.0);
    }
}
