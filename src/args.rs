//! Cargo retries oversized invocations with one UTF-8 argument per line.
//! Inspect only that format. Leave expansion and all other formats to rustc.
use std::{
    env,
    ffi::{OsStr, OsString},
    fs,
    hash::{BuildHasher, RandomState},
    io::{self, Read, Write},
    path::{Path, PathBuf},
    process::{self, Command},
};

// Only limits the extra inspection. Larger files still go to the compiler.
const MAX_BYTES: u64 = 16 * 1024 * 1024;

pub(crate) fn cargo_file<T: AsRef<OsStr> + From<String>>(args: &[T]) -> Option<Vec<T>> {
    let [file] = args else { return None };
    let path = Path::new(file.as_ref().to_str()?.strip_prefix('@')?);
    let id = path.file_name()?.to_str()?.strip_prefix("cargo-argfile.")?;
    if id.is_empty()
        || !id.bytes().all(|b| b.is_ascii_alphanumeric())
        || !path.is_absolute()
        || path.parent()? != env::temp_dir()
    {
        return None;
    }
    let meta = path.symlink_metadata().ok()?;
    if !meta.is_file() || meta.len() > MAX_BYTES {
        return None;
    }
    let mut text = String::new();
    fs::File::open(path)
        .ok()?
        .take(MAX_BYTES + 1)
        .read_to_string(&mut text)
        .ok()?;
    if text.len() as u64 != meta.len() || !text.ends_with('\n') {
        return None;
    }
    // rustc uses str::lines, with no shell quoting or recursive expansion.
    let mut expanded = Vec::new();
    for line in text.lines() {
        if expanded.len() == 65_536 || !plain(line) {
            return None;
        }
        expanded.push(T::from(line.to_owned()));
    }
    Some(expanded)
}

fn plain(arg: &str) -> bool {
    !arg.starts_with('@') && !arg.contains(['\0', '\r', '\n'])
}

// Count conservatively. Each encoded byte needs at most one UTF-16 unit,
// plus possible escaping for quotes and backslashes, two quotes and a space.
pub(crate) fn overlong(cmd: &Command, args: &[OsString], prefix: Option<&OsStr>) -> bool {
    let upper = std::iter::once(cmd.get_program())
        .chain(cmd.get_args())
        .chain(prefix)
        .chain(args.iter().map(OsString::as_os_str))
        .map(|s| {
            let bytes = s.as_encoded_bytes();
            bytes.len() + 3 + bytes.iter().filter(|&&b| matches!(b, b'"' | b'\\')).count()
        })
        .sum::<usize>();
    upper >= 32_767
}

pub(crate) struct Response(PathBuf);

impl Response {
    // Only the private copy may be rewritten. The Cargo-owned file must
    // stay usable for diagnostics or a fallback to the original command.
    pub(crate) fn append(
        cmd: &mut Command,
        args: &[OsString],
        was_file: bool,
        prefix: Option<&OsStr>,
    ) -> io::Result<Option<Self>> {
        if !(was_file || cfg!(windows) && overlong(cmd, args, prefix)) {
            cmd.args(prefix).args(args);
            return Ok(None);
        }
        // A workspace wrapper can have a separate compiler path in front
        // of the flags. Never hide that positional argument in an argfile.
        if !was_file && args.first().is_none_or(|a| a != "--crate-name") {
            return Err(io::Error::other("nonstandard compiler argument layout"));
        }
        let mut bytes = Vec::new();
        for arg in args {
            let line = arg
                .to_str()
                .filter(|s| plain(s))
                .ok_or_else(|| io::Error::other("cannot encode shared compiler arguments"))?;
            bytes.extend_from_slice(line.as_bytes());
            bytes.push(b'\n');
        }
        let file = Self::write("skyforge-argfile.", &bytes)?;
        // The driver consumes private options before expanding @files.
        // Keep cmd untouched until the rewrite succeeded.
        cmd.args(prefix).arg(file.argument());
        Ok(Some(file))
    }

    fn write(prefix: &str, bytes: &[u8]) -> io::Result<Self> {
        let nonce = RandomState::new().hash_one(process::id());
        let path = env::temp_dir().join(format!("{prefix}{nonce:016x}"));
        if !path.is_absolute() || path.to_str().is_none() {
            return Err(io::Error::other("invalid compiler argument file path"));
        }
        let mut options = fs::OpenOptions::new();
        options.write(true).create_new(true);
        #[cfg(unix)]
        {
            use std::os::unix::fs::OpenOptionsExt;
            options.mode(0o600);
        }
        let mut handle = options.open(&path)?;
        let file = Self(path);
        let result = handle.write_all(bytes);
        drop(handle);
        result?;
        Ok(file)
    }

    fn argument(&self) -> OsString {
        let mut arg = OsString::from("@");
        arg.push(&self.0);
        arg
    }
}

impl Drop for Response {
    fn drop(&mut self) {
        let _ = fs::remove_file(&self.0);
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn cargo(bytes: &[u8]) -> Response {
        Response::write("cargo-argfile.", bytes).unwrap()
    }

    #[test]
    fn both_lease_paths_see_the_same_cargo_arguments() {
        let flags = [
            "--crate-name",
            "example",
            "--test",
            "--emit=dep-info,link",
            "--out-dir",
            r"C:\a b\é",
            "--cfg",
            r#"feature="two words""#,
            "",
            "-C",
            "incremental=private dir",
        ];
        let text = flags.join("\r\n") + "\r\n";
        let file = cargo(text.as_bytes());
        let path = file.argument();
        let wrapper = cargo_file(std::slice::from_ref(&path)).unwrap();
        let native = cargo_file(&[path.into_string().unwrap()]).unwrap();
        assert_eq!(wrapper, flags.map(OsString::from));
        assert_eq!(native, flags);
        assert!(crate::links_executable(&wrapper));
        assert!(crate::links_executable(&native));
        assert_eq!(
            crate::value(&wrapper, "--out-dir"),
            Some(OsStr::new(flags[5]))
        );
    }

    #[test]
    fn leaves_unsupported_input_to_the_compiler() {
        let other = Response::write("unrelated.", b"--test\n").unwrap();
        assert!(cargo_file(&[other.argument()]).is_none());
        assert!(cargo_file(&[String::from("@cargo-argfile.x")]).is_none());
        let file = cargo(b"--crate-name\nunit\n");
        assert!(cargo_file(&[file.argument(), "--test".into()]).is_none());
        for bytes in [
            b"@nested\n".as_slice(),
            b"\xff\n",
            b"a\0b\n",
            b"a\rb\n",
            b"partial",
        ] {
            let file = cargo(bytes);
            assert!(cargo_file(&[file.argument()]).is_none());
        }
    }

    #[test]
    fn shared_copy_preserves_arguments_and_is_removed_after_use() {
        let original = b"--crate-name\nunit\n-C\nincremental=before\n";
        let input = cargo(original);
        let mut flags = cargo_file(&[input.argument()]).unwrap();
        flags[3] = "incremental=two words".into();
        flags.push("--remap-path-prefix=/a b=/src".into());
        let mut cmd = Command::new("rustc");
        cmd.arg("--skyforge-link=1:2");
        let seed = OsStr::new("--skyforge-seed=0123456789abcdef");
        let private = Response::append(&mut cmd, &flags, true, Some(seed))
            .unwrap()
            .unwrap();
        let path = private.0.clone();
        assert_eq!(
            cmd.get_args().map(OsStr::to_owned).collect::<Vec<_>>(),
            [
                OsString::from("--skyforge-link=1:2"),
                seed.to_owned(),
                private.argument()
            ]
        );
        assert_eq!(
            fs::read_to_string(&path).unwrap(),
            "--crate-name\nunit\n-C\nincremental=two words\n--remap-path-prefix=/a b=/src\n"
        );
        drop(private);
        assert!(!path.exists());
        assert_eq!(fs::read(input.0.as_path()).unwrap(), original);
    }

    #[test]
    fn unsupported_rewrite_does_not_partially_modify_command() {
        let mut cmd = Command::new("rustc");
        for flag in ["a\nb", "trailing\r", "@nested"] {
            assert!(Response::append(
                &mut cmd,
                &["--test".into(), flag.into()],
                true,
                Some(OsStr::new("--private"))
            )
            .is_err());
            assert_eq!(cmd.get_args().count(), 0);
        }
        assert!(Response::append(&mut cmd, &["--test".into()], false, None)
            .unwrap()
            .is_none());
        assert_eq!(cmd.get_args().next(), Some(OsStr::new("--test")));
    }

    #[test]
    fn oversized_transformed_windows_command_uses_a_file() {
        let mut cmd = Command::new("rustc");
        let flags = [
            "--crate-name".into(),
            "unit".into(),
            format!("-L{}", "a".repeat(33_000)).into(),
        ];
        assert!(overlong(&cmd, &flags, None));
        let file = Response::append(&mut cmd, &flags, false, None).unwrap();
        if cfg!(windows) {
            let file = file.unwrap();
            assert_eq!(cmd.get_args().count(), 1);
            assert_eq!(cmd.get_args().next(), Some(file.argument().as_os_str()));
        } else {
            assert!(file.is_none());
            assert_eq!(cmd.get_args().count(), flags.len());
        }
    }
}
