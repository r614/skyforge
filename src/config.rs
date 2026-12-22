//! Preserve an existing sccache setting when the subcommand installs its own
//! RUSTC_WRAPPER. This is a conservative hint, not a general Cargo TOML parser.
//! Includes, multiline strings, inline build tables, relative executable paths,
//! and complex escapes can require explicit SKYFORGE_INNER_WRAPPER.
use std::{
    env,
    ffi::OsString,
    fs, io,
    path::{Path, PathBuf},
};

pub fn sccache() -> Result<Option<OsString>, ()> {
    // Cargo treats an empty RUSTC_WRAPPER as an explicit reset.
    if env::var_os("RUSTC_WRAPPER").is_some() || env::var_os("SKYFORGE_INNER_WRAPPER").is_some() {
        return Ok(None);
    }
    if env::args_os()
        .take_while(|a| a != "--")
        .any(|a| a == "--config" || a.to_string_lossy().starts_with("--config="))
    {
        return Err(());
    }
    if let Some(wrapper) = env::var_os("CARGO_BUILD_RUSTC_WRAPPER") {
        return classify(wrapper.to_str().ok_or(())?);
    }
    discover(config_dirs()?)
}

fn config_dirs() -> Result<Vec<PathBuf>, ()> {
    let cwd = env::current_dir().map_err(|_| ())?;
    let home = env::var_os("CARGO_HOME")
        .filter(|v| !v.is_empty())
        .map(PathBuf::from)
        .or_else(|| {
            env::var_os(if cfg!(windows) { "USERPROFILE" } else { "HOME" })
                .filter(|v| !v.is_empty())
                .map(|p| PathBuf::from(p).join(".cargo"))
        });
    Ok(cwd
        .ancestors()
        .map(|dir| dir.join(".cargo"))
        .chain(home)
        .collect())
}

// Automatic sessions substitute a compiler driver. Don't try to emulate
// Cargo's config merging. A plain job count cannot select another compiler.
// Let Cargo resolve it, including precedence across files and the CLI.
pub fn automatic_session() -> bool {
    for key in ["RUSTC_WRAPPER", "CARGO_BUILD_RUSTC_WRAPPER"] {
        if let Some(value) = crate::variable(key) {
            if value.to_str().and_then(named).is_none() {
                return false;
            }
        }
    }
    let Ok(dirs) = config_dirs() else {
        return false;
    };
    for dir in dirs {
        for filename in ["config", "config.toml"] {
            let path = dir.join(filename);
            match fs::metadata(&path) {
                Err(e) if e.kind() == io::ErrorKind::NotFound => continue,
                Ok(m) if m.is_file() && m.len() <= 1024 * 1024 => {}
                _ => return false,
            }
            if !fs::read_to_string(path).is_ok_and(|text| session_config(&text)) {
                return false;
            }
            break;
        }
    }
    true
}

fn session_config(text: &str) -> bool {
    let mut in_build = false;
    let mut jobs = false;
    let mut has_wrapper = false;
    for line in text.trim_start_matches('\u{feff}').lines().map(str::trim) {
        if line.is_empty() || line.starts_with('#') {
            continue;
        }
        if let Some(tail) = line.strip_prefix("[build]") {
            let tail = tail.trim_start();
            if in_build || jobs || has_wrapper || !(tail.is_empty() || tail.starts_with('#')) {
                return false;
            }
            in_build = true;
            continue;
        }
        let Some((key, value)) = line.split_once('=') else {
            return false;
        };
        let key = if in_build {
            key.trim()
        } else if let Some((prefix, name)) = key.split_once('.') {
            if prefix.trim() != "build" {
                return false;
            }
            name.trim()
        } else {
            return false;
        };
        match key {
            "jobs" if !jobs => {
                let count = value.split('#').next().unwrap_or_default().trim();
                if !count.parse::<i32>().is_ok_and(|n| n != 0) {
                    return false;
                }
                jobs = true;
            }
            "rustc-wrapper" if !has_wrapper => has_wrapper = true,
            _ => return false,
        }
    }
    !has_wrapper
        || wrapper(text)
            .ok()
            .flatten()
            .is_some_and(|v| named(&v).is_some())
}

fn named(value: &str) -> Option<OsString> {
    let path = Path::new(value);
    let name = path.file_name()?.to_str()?;
    if (name == "sccache" || cfg!(windows) && name == "sccache.exe")
        && (value == name || path.is_absolute() && value.ends_with(name))
    {
        Some(value.into())
    } else {
        None
    }
}

// The closest definition wins, including an empty string or a different
// wrapper. Never fall through to a parent on a read or interpretation error.
fn classify(value: &str) -> Result<Option<OsString>, ()> {
    if value.is_empty() {
        Ok(None)
    } else {
        named(value).map(Some).ok_or(())
    }
}

fn discover(dirs: impl IntoIterator<Item = PathBuf>) -> Result<Option<OsString>, ()> {
    for dir in dirs {
        for filename in ["config", "config.toml"] {
            let path = dir.join(filename);
            match fs::metadata(&path) {
                Err(e) if e.kind() == io::ErrorKind::NotFound => continue,
                Ok(m) if m.is_file() && m.len() <= 1024 * 1024 => {}
                _ => return Err(()),
            }
            let text = fs::read_to_string(path).map_err(|_| ())?;
            if let Some(value) = wrapper(&text)? {
                return classify(&value);
            }
            // Cargo prefers the extensionless file if both exist.
            break;
        }
    }
    Ok(None)
}

fn wrapper(text: &str) -> Result<Option<String>, ()> {
    let mut table = "";
    for line in text.trim_start_matches('\u{feff}').lines().map(str::trim) {
        if line.starts_with('#') {
            continue;
        }
        if line.contains("\"\"\"") || line.contains("'''") {
            return Err(());
        }
        if line.starts_with('[') {
            table = line.split_once(']').ok_or(())?.0[1..].trim();
            continue;
        }
        let Some((key, value)) = line.split_once('=') else {
            continue;
        };
        let key = key.trim();
        if key.contains('\\')
            || (table.is_empty() && matches!(key.trim_matches(['\'', '"']), "include" | "build"))
        {
            return Err(());
        }
        let direct = table == "build" && key == "rustc-wrapper";
        let dotted = table.is_empty()
            && key
                .split_once('.')
                .is_some_and(|(a, b)| a.trim() == "build" && b.trim() == "rustc-wrapper");
        if !direct && !dotted {
            if key.contains("rustc-wrapper") {
                return Err(());
            }
            continue;
        }
        let value = value.trim_start();
        let quote = value
            .chars()
            .next()
            .filter(|c| matches!(c, '\'' | '"'))
            .ok_or(())?;
        let (path, tail) = value[1..].split_once(quote).ok_or(())?;
        let tail = tail.trim_start();
        if !tail.is_empty() && !tail.starts_with('#') {
            return Err(());
        }
        if quote == '\'' {
            return Ok(Some(path.into()));
        }
        // Basic TOML strings escape Windows separators. Reject other escapes.
        let unescaped = path.replace("\\\\", "\\");
        if unescaped.replace('\\', "\\\\") != path {
            return Err(());
        }
        return Ok(Some(unescaped));
    }
    Ok(None)
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn automatic_compiler_defers_unknown_configuration() {
        assert!(session_config(
            "# comment\n[build]\nrustc-wrapper='sccache'"
        ));
        assert!(session_config("build.rustc-wrapper = 'sccache'"));
        assert!(session_config("[build] # local\njobs=1 # serial"));
        assert!(session_config("build.jobs = 2"));
        assert!(session_config(
            "build . jobs = -1\nbuild.rustc-wrapper='sccache'"
        ));
        assert!(session_config("[build]\nrustc-wrapper='sccache'\njobs=1"));
        for config in [
            "[build]\njobs = 1\nrustc = 'custom'",
            "[build]\njobs=1\nrustc-wrapper='custom'",
            "[build]\njobs=1\njobs=2",
            "[build]\njobs=1\n[env]\nRUSTC='custom'",
            "[build]\njobs=1\nrustc-wrapper='sccache'\nrustc-wrapper='other'",
            "[build]\njobs=0",
            "[build]\njobs='1'",
            "[build]\njobs=2 + 1",
            "[build] trailing\njobs=1",
            "build.jobs=1\ninclude='custom.toml'",
            "other.jobs=1",
            "jobs=1",
        ] {
            assert!(!session_config(config), "{config}");
        }
        assert!(!session_config("[build]\nrustc = 'driver'"));
        assert!(!session_config(
            "[build]\nrustc-wrapper='sccache'\nrustc = 'driver'"
        ));
        assert!(!session_config("[env]\nRUSTC = 'driver'"));
        assert!(!session_config("include = 'nested.toml'"));
    }
    #[test]
    fn simple_toml_only() {
        for text in [
            "[build] # note\nrustc-wrapper='sccache'",
            "build . rustc-wrapper = \"sccache\" # note",
        ] {
            assert_eq!(wrapper(text).unwrap().as_deref(), Some("sccache"));
        }
        assert_eq!(
            wrapper(r#"build.rustc-wrapper = "C:\\my tools\\sccache.exe""#)
                .unwrap()
                .as_deref(),
            Some(r"C:\my tools\sccache.exe")
        );
        assert!(wrapper("alias = '''\n[build]\nrustc-wrapper='sccache'\n'''").is_err());
        assert!(wrapper("include='other.toml'").is_err());
        for name in [
            "sccache.cmd",
            "sccache --flag",
            "tools/sccache",
            "other",
            "",
        ] {
            assert!(named(name).is_none());
        }
    }

    #[test]
    fn nearest_setting_shadows_home() -> io::Result<()> {
        let root = env::temp_dir().join(format!("skyforge-config-{}", std::process::id()));
        fs::create_dir(&root)?;
        let local = root.join("local");
        let home = root.join("home");
        fs::create_dir(&local)?;
        fs::create_dir(&home)?;
        let read = || discover([local.clone(), home.clone()]);
        fs::write(home.join("config.toml"), "[build]\nrustc-wrapper='sccache'")?;
        fs::write(local.join("config.toml"), "[build]\njobs=2")?;
        assert_eq!(read(), Ok(Some("sccache".into())));
        fs::write(local.join("config.toml"), "build.rustc-wrapper='other'")?;
        assert!(read().is_err());
        fs::write(local.join("config"), "build.rustc-wrapper='sccache'")?;
        assert_eq!(read(), Ok(Some("sccache".into())));
        fs::write(local.join("config"), "build.rustc-wrapper=''")?;
        assert_eq!(read(), Ok(None));
        fs::remove_dir_all(root)
    }
}
