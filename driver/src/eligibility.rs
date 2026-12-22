// Framing relies on Cargo JSON, with no arbitrary output on stdout. Refuse
// response files, compiler probes, explicit dynamic dependencies, and inputs
// that could read our control pipe. The caller can dispatch them as usual.
pub fn eligible(args: &[&str]) -> bool {
    check(args, false)
}

// A captured compiler has no request or status bytes on standard I/O.
// Only final tests can buffer output until completion. Libraries may
// need to signal metadata availability before codegen finishes.
pub fn captured_test(args: &[&str]) -> bool {
    args.contains(&"--test") && check(args, true)
}

fn check(args: &[&str], capture: bool) -> bool {
    // rustc expands response files even in the value position of an option.
    if !args.contains(&"--crate-name")
        || !args.contains(&"--out-dir")
        || args
            .iter()
            .any(|s| *s == "-" || s.starts_with('@') || s.starts_with("-Z") || s.starts_with("-o"))
    {
        return false;
    }
    let mut json = false;
    let mut emit = false;
    let mut incremental = false;
    let mut unit = false;
    let mut flags = args.iter().copied();
    while let Some(flag) = flags.next() {
        let (key, value) = flag
            .split_once('=')
            .map_or((flag, None), |(k, v)| (k, Some(v)));
        let mut read = || value.or_else(|| flags.next());
        match key {
            "--error-format" => json = read() == Some("json"),
            "--emit" => {
                let Some(kinds) = read() else { return false };
                for kind in kinds.split(',') {
                    match kind {
                        "link" => emit = true,
                        "metadata" if !capture => emit = true,
                        "dep-info" => {}
                        _ => return false,
                    }
                }
            }
            "--crate-type" => {
                if !matches!(read(), Some("lib" | "rlib" | "bin")) {
                    return false;
                }
                unit = true;
            }
            "--test" => unit = true,
            "--extern" => {
                if !read().is_some_and(|s| {
                    s.contains('=')
                        && (s.ends_with(".rlib")
                            || s.ends_with(".rmeta")
                            || capture && s.ends_with(std::env::consts::DLL_SUFFIX))
                }) {
                    return false;
                }
            }
            "incremental" | "-Cincremental" => incremental = value.is_some(),
            "--codegen" | "--print" | "--sysroot" | "--explain" | "--skyforge-link"
            | "--version" | "-V" | "--help" | "-h" | "--target" | "linker" | "-Clinker"
            | "llvm-args" | "-Cllvm-args" => return false,
            _ => {}
        }
    }
    json && emit && incremental && unit
}
