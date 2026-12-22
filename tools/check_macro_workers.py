"""Check a test binary whose macro dependency is only used on some edits."""
import argparse
import json
import os
from pathlib import Path
import tempfile
import time

from check_persistent import FOLDER, SUFFIX, environment, run
from compare import port
from profile_edit import limit_cpus, numbers


MACRO = r"""
use proc_macro::TokenStream;
use std::{fs, io::{Read, Write}, sync::atomic::{AtomicBool, Ordering}, time::Duration};

#[proc_macro]
pub fn value(input: TokenStream) -> TokenStream {
    static LOADED: AtomicBool = AtomicBool::new(false);
    assert!(!LOADED.swap(true, Ordering::SeqCst), "stale proc macro");
    let mut runs = fs::OpenOptions::new().create(true).append(true).open("macro-runs").unwrap();
    writeln!(runs, "{input}").unwrap();
    let (tx, rx) = std::sync::mpsc::channel();
    std::thread::spawn(move || tx.send(std::io::stdin().read(&mut [0]).unwrap()).unwrap());
    assert_eq!(rx.recv_timeout(Duration::from_secs(2)), Ok(0));
    for mut stream in [Box::new(std::io::stdout()) as Box<dyn Write>, Box::new(std::io::stderr())] {
        // Both normal frame delimiters and an apparent success code.
        stream.write_all(b"macro output\x00\x00\n").unwrap();
        stream.flush().unwrap();
    }
    if input.to_string() == "exit" {
        std::process::exit(0);
    }
    format!("({input} + EXTRA)").parse().unwrap()
}
"""


def check(tree, launcher, reexport):
    tree.mkdir()
    (tree / "home").mkdir()
    home = tree / "home"
    env = dict(environment(), CARGO_HOME=str(tree / "cargo"), CARGO_INCREMENTAL="1",
               SKYFORGE_SESSION_TRACE="1", SKYFORGE_CAPTURE_TESTS="1", SKYFORGE_PORT=str(port()),
               SKYFORGE_RUSTC_WORKERS="1", SKYFORGE_BACKEND_JOBS="1", RUST_TEST_THREADS="1")
    env.setdefault("RUSTUP_HOME", str(Path.home() / ".rustup"))
    env["SKYFORGE_PERSIST"] = "1"
    (tree / ".cargo").mkdir()
    config = tree / ".cargo/config.toml"
    if reexport:
        # The pinned ripgrep project selects the static CRT on MSVC.
        flag = "target-feature=+crt-static" if os.name == "nt" else "target-cpu=generic"
        config.write_text(f'[build]\nrustflags = ["-C", "{flag}"]\n')
    env["LOCALAPPDATA" if os.name == "nt" else "HOME"] = str(home)
    package = '[package]\nname="NAME"\nversion="0.1.0"\nedition="2021"\n[lib]\npath="lib.rs"\n'
    (tree / "mac").mkdir()
    (tree / "mac/Cargo.toml").write_text(package.replace("NAME", "mac") + 'proc-macro=true\n')
    macros = tree / "mac/lib.rs"
    macros.write_text(MACRO.replace("EXTRA", "0"))
    dep = "facade" if reexport else "mac"
    if reexport:
        (tree / dep).mkdir()
        (tree / dep / "Cargo.toml").write_text(
            package.replace("NAME", dep) + '[dependencies]\nmac={path="../mac"}\n')
        (tree / dep / "lib.rs").write_text("pub use mac::value;")
    (tree / "Cargo.toml").write_text(package.replace("NAME", "capture_case")
                                    + f'[workspace]\n[dev-dependencies]\n{dep}={{path="{dep}"}}\n')
    src = tree / "lib.rs"
    src.touch()
    run(["cargo", "generate-lockfile", "--offline"], tree, env)
    cmd = [launcher, "test", "--release", "--frozen", "--lib"]

    def write_source(expr, expected):
        (tree / "expected").write_text(str(expected))
        src.write_text('#[test] fn result() { assert_eq!(std::fs::read_to_string("expected").unwrap(), '
                       f'({expr}).to_string()); }}\n')

    def messages(log):
        return [line for line in log.splitlines() if "macro output" in line]

    # Cargo may filter control characters when displaying raw rustc
    # diagnostics. Use its own behavior as the display oracle.
    write_source(f"{dep}::value!(9)", 9)
    _, ordinary = run(["cargo", *cmd[1:]], tree, env, required_stdout="test result: ok. 1 passed")
    reference = messages(ordinary)
    assert reference, ordinary[-1000:]
    runs = ["9"]
    requests = [1, 2, 3, 1, 1, 1, 2, None, 1]
    for value, request in enumerate(requests, start=10):
        invoke = value in (12, 13, 14, 17)
        abort = value == 17
        if value == 14:
            macros.write_text(MACRO.replace("EXTRA", "10"))
        arg = "exit" if abort else str(value)
        expr = f"{dep}::value!({arg})" if invoke else arg
        expected = value + (10 if invoke and value >= 14 else 0)
        write_source(expr, expected)
        ms, log = run(cmd, tree, env, success=not abort, timeout=30,
                      required_stdout=None if abort else "test result: ok. 1 passed")
        if invoke:
            runs.append(arg)
        actual = tree / "macro-runs"
        assert (actual.read_text().splitlines() if actual.exists() else []) == runs
        if abort:
            assert "exited before returning a result" in log, log[-1600:]
        else:
            assert numbers(log, "request") == [request], log[-1700:]
            assert ("worker retired for" in log) == invoke, log[-1700:]
            assert messages(log) == (reference if invoke else []), (messages(log), reference)
        print(json.dumps(dict(reexport=reexport, value=value, invocation=invoke, failed=abort,
                              worker=numbers(log, "request"), retired="worker retired for" in log,
                              runs=len(runs) - 1, verified=True, diagnostic_ms=ms)), flush=True)
    state = home / ".skyforge/sessions-v2"
    worker, = state.glob("*/test-*")
    assert (worker / "idle").is_file()
    assert not any((worker / output).stat().st_size for output in ("out", "err"))
    # An ordinary diagnostic must take the failure path, without replay.
    write_source(f"{dep}::value!(20)", 30)
    with src.open("a") as contents:
        contents.write('compile_error!("expected capture error");\n')
    _, log = run(cmd, tree, env, success=False)
    assert "expected capture error" in log and "exited before returning" not in log, log[-1500:]
    assert numbers(log, "request") == [2], log[-1500:]
    assert actual.read_text().splitlines() == runs + ["20"]
    write_source("21", 21)
    _, log = run(cmd, tree, env, required_stdout="test result: ok. 1 passed")
    assert numbers(log, "request") == [1] and not messages(log), log[-1500:]
    assert actual.read_text().splitlines() == runs + ["20"]
    print(json.dumps(dict(reexport=reexport, diagnostic="compile_error", recovered=True,
                          invocations=1, verified=True)), flush=True)
    run([launcher, "session", "shutdown"], tree, env, required_stdout="skipped 0 busy")
    assert not any(state.glob("*/test-*"))
    if not reexport:
        config.write_text('[build]\nrustflags = ["--cfg", "custom_probe"]\n')
        write_source("19", 19)
        _, log = run(cmd, tree, env, required_stdout="test result: ok. 1 passed")
        assert "spawned=0 reused=0" in log and not numbers(log, "request"), log[-1300:]
        print(json.dumps(dict(unsupported_flags="one-shot", verified=True)), flush=True)
        run([launcher, "session", "shutdown"], tree, env, required_stdout="skipped 0 busy")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--launcher", type=Path, default=FOLDER / ("skyforge" + SUFFIX))
    parser.add_argument("--cpus", type=int, nargs="+")
    args = parser.parse_args()
    limit_cpus(args.cpus)
    with tempfile.TemporaryDirectory() as temp:
        for reexport in (False, True):
            try:
                check(Path(temp) / ("indirect" if reexport else "direct"), args.launcher.resolve(strict=True), reexport)
            except Exception:
                time.sleep(11)  # let any surviving private host exit before cleanup
                raise
