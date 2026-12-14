"""Check the fixed-command rustc protocol and compare real warm compiler runs."""
import argparse
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
import json
import os
from pathlib import Path
import re
import socket
from statistics import median
import subprocess
import sys
from tempfile import TemporaryDirectory
from time import monotonic, perf_counter_ns


SUFFIX = ".exe" if os.name == "nt" else ""
WORKER = "--skyforge-worker-v1"
BASE = ["--edition=2021", "--crate-name", "work", "--error-format=json",
        "--json=diagnostic-rendered-ansi,artifacts,future-incompat",
        "--emit=dep-info,link", "--out-dir", ".", "-C", "incremental=inc",
        "-C", "opt-level=3", "work.rs"]


def frame(pipe):
    data = bytearray()
    while True:
        chunk = pipe.read1(16 * 1024)
        if not chunk:
            raise RuntimeError("worker ended during request\n" + data.decode(errors="replace"))
        text, end, rest = chunk.partition(b"\0")
        data.extend(text)
        if end:
            return rest or pipe.read(1), data.decode("utf-8")


@contextmanager
def worker(driver, args, root, env):
    child = subprocess.Popen([driver, WORKER, *args], cwd=root, env=env, stdin=subprocess.PIPE,
                             stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    with child, ThreadPoolExecutor(2) as readers:
        def run(expected=0):
            child.stdin.write(b"R")
            child.stdin.flush()
            both = [readers.submit(frame, pipe) for pipe in (child.stdout, child.stderr)]
            (status, stdout), (reply, stderr) = [f.result(timeout=60) for f in both]
            if status != bytes([expected]) or reply != status or stdout:
                raise RuntimeError((status, reply, expected, stdout, stderr))
            if expected:
                child.wait(timeout=10)
            return stderr

        try:
            yield run
            child.stdin.close()
            if child.wait(timeout=10) or child.stderr.read() or child.stdout.read():
                raise RuntimeError("worker did not exit cleanly")
        finally:
            if child.poll() is None:
                child.kill()


def cancel(driver, args, root, env):
    # Hold the single link slot to cancel after analysis, while the compiler
    # holds its lease and a working incremental session. No race against LINK.
    broker = driver.with_name("cargo-skyforge" + SUFFIX)

    def wait_for(state):
        until = monotonic() + 10
        while True:
            info = subprocess.check_output([broker, "skyforge", "status"], env=env, text=True)
            if state in info:
                return
            if monotonic() >= until:
                raise RuntimeError(info)

    source = root / "work.rs"
    source.write_text('#[test] fn interrupted() { panic!() }', encoding="ascii")
    with socket.create_connection(("127.0.0.1", int(env["SKYFORGE_PORT"])), timeout=5) as lease:
        lease.sendall(b"SKF1P" + b"0" * 16)
        with lease.makefile("rb") as reply:
            if reply.read(6) != b"SKF1\x01\x02":
                raise RuntimeError("missing link slot")
        with subprocess.Popen([driver, WORKER, *args], cwd=root, env=env, stdin=subprocess.PIPE,
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE) as child:
            try:
                child.stdin.write(b"R")
                child.stdin.flush()
                wait_for("active=1 queued=1")
            finally:
                child.kill()
            out, err = child.communicate(timeout=10)
            if not child.returncode or b"\0" in out or b"\0" in err:
                raise RuntimeError("cancelled worker reported a result")
            wait_for("active=0 queued=0")
    source.write_text("#[test] fn recovered() {}", encoding="ascii")
    with worker(driver, args, root, env) as run:
        run()
    output = subprocess.check_output([root / ("work" + SUFFIX)], cwd=root, text=True)
    if "test recovered ... ok" not in output:
        raise RuntimeError(output)


def validate(driver, rustc, root, env):
    args = [*BASE, "--test", "--extern", "dep=libdep.rlib"]
    # Unsupported is the only response permitting dispatch to another process.
    for flags in (["@options"], ["--extern", "@name=bad.rlib"], ["--extern", "macro=macro.dll"],
                  ["--print=cfg"], ["-o-"], ["-"]):
        with worker(driver, args + flags, root, env) as run:
            if run(2):
                raise RuntimeError("unexpected output on fallback")
    if list(root.iterdir()):
        raise RuntimeError("unsupported request produced artifacts")
    malformed = subprocess.run([driver, WORKER, *args], cwd=root, env=env, input=b"?",
                               capture_output=True, timeout=10)
    if not malformed.returncode or malformed.stdout or malformed.stderr:
        raise RuntimeError("accepted an invalid request")

    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = str(sock.getsockname()[1])
    scheduled = dict(env, SKYFORGE_NATIVE_SCHEDULE="1", SKYFORGE_TRACE="1",
                     SKYFORGE_JOBS="1", SKYFORGE_LINK_JOBS="1", SKYFORGE_PORT=port,
                     SKYFORGE_IDLE_SECS="10")
    broker = driver.with_name("cargo-skyforge" + SUFFIX)
    source = root / "work.rs"
    with worker(driver, args, root, scheduled) as run:
        # Reuse the spelling of all paths while changing dependency ABI, body,
        # generated input and the test assertion independently of the compiler.
        source.write_text(
            '#[test] fn check() {\n'
            '    let v = include_str!("included").parse::<u64>().unwrap();\n'
            '    let expected = std::fs::read_to_string("expected").unwrap();\n'
            '    assert_eq!((dep::value().0 as u64 + v).to_string(), expected);\n'
            '    assert_eq!(file!(), "work.rs");\n'
            '    assert!(option_env!("RUSTC_BOOTSTRAP").is_none());\n'
            '}\n', encoding="ascii")
        for i, (ty, value, included) in enumerate([
            ("u32", 1, 3), ("u32", 1, 5), ("u32", 2, 5), ("u64", 3, 5), ("u32", 4, 6),
        ]):
            if i != 1:  # Second request changes included data only.
                (root / "dep.rs").write_text(
                    f"pub struct Data(pub {ty}); pub fn value() -> Data {{ Data({value}) }}",
                    encoding="ascii")
                subprocess.run([rustc, "dep.rs", "--crate-type=rlib"], cwd=root, env=env, check=True)
            (root / "included").write_text(str(included), encoding="ascii")
            (root / "expected").write_text(str(value + included), encoding="ascii")
            result = run()
            if (f"worker request={i + 1} " not in result or "phase_slot=1" not in result
                    or "typeck_runs=" not in result):
                raise RuntimeError(result)
            output = subprocess.check_output([root / ("work" + SUFFIX)], cwd=root, text=True)
            if "test check ... ok" not in output:
                raise RuntimeError(output)
            status = subprocess.check_output([broker, "skyforge", "status"], env=scheduled, text=True)
            if "active=0 " not in status or f"grants={2 * (i + 1)} " not in status:
                raise RuntimeError(status)
        # Force several pipe reads. Rustc JSON has to escape the NUL, leaving
        # the status delimiter unambiguous even on the error path.
        message = "broken\\0source" + "x" * 65536
        source.write_text(f'compile_error!("{message}");', encoding="ascii")
        error = run(1)
        if "broken" not in error or len(error) < 65536:
            raise RuntimeError("missing diagnostic")
    cancel(driver, args, root, scheduled)

    # rustc intentionally leaks loaded macro libraries. A macro hidden behind
    # a plain rlib must cause successful retirement, even without --extern DLL.
    suffix = ("mac.dll" if os.name == "nt" else
              "libmac.dylib" if sys.platform == "darwin" else "libmac.so")
    (root / "mac.rs").write_text(
        "extern crate proc_macro; use proc_macro::TokenStream;\n"
        '#[proc_macro] pub fn value(_: TokenStream) -> TokenStream { "42".parse().unwrap() }',
        encoding="ascii")
    subprocess.run([rustc, "mac.rs", "--crate-type=proc-macro"], cwd=root, env=env, check=True)
    (root / "dep.rs").write_text("pub use mac::value;", encoding="ascii")
    subprocess.run([rustc, "--edition=2021", "dep.rs", "--crate-type=rlib", "--extern", "mac=" + suffix],
                   cwd=root, env=env, check=True)
    source.write_text("#[test] fn check_macro(){ assert_eq!(dep::value!(), 42); }", encoding="ascii")
    with worker(driver, [*args, "-L", "dependency=."], root, env) as run:
        run(3)
    output = subprocess.check_output([root / ("work" + SUFFIX)], cwd=root, text=True)
    if "test check_macro ... ok" not in output:
        raise RuntimeError(output)
    # The lifetime limit must preserve the final successful result. The
    # process should exit even when the client keeps the request pipe open.
    source.write_text("pub fn retained() -> usize { 1 }", encoding="ascii")
    metadata = [a for a in BASE if not a.startswith("--emit=")]
    metric = {"win32": "private_bytes", "linux": "anon_swap_bytes"}.get(sys.platform, "rss_bytes")
    samples = []
    with worker(driver, [*metadata, "--emit=metadata", "--crate-type=lib"], root,
                dict(env, SKYFORGE_TRACE="1")) as run:
        for request in range(1, 33):
            result = run(3 if request == 32 else 0)
            amount = re.search(fr"worker request={request} {metric}=(\d+)", result)
            if (not amount or not int(amount[1])
                    or f"typeck_runs={int(request == 1)} " not in result):
                raise RuntimeError(result)
            samples.append(int(amount[1]))
    print(json.dumps(dict(protocol="ok", scheduling="ok", invalidation="ok", macro="retired",
                          cancellation="ok", requests=len(samples), **{metric: samples})))


def compare(driver, rustc, root, env, rounds):
    args = [*BASE, "--crate-type=bin"]
    modes = ["rustc", "driver", "worker"]
    rows = []
    for mode in modes:
        (root / mode).mkdir()
    # Priming the resident process is outside the edit loop. This is a single
    # compiler microbenchmark. It does not include Cargo or test startup.
    with worker(driver, args, root / "worker", env) as run:
        for trial in range(-2, rounds):
            for mode in (modes if trial % 2 == 0 else modes[::-1]):
                cwd = root / mode
                source = "".join(
                    f"#[inline(never)] fn f{i}(x:u32)->u32{{x.wrapping_add({i})}}\n"
                    for i in range(80))
                calls = "+".join(f"f{i}(x)" for i in range(80))
                source += ('fn main(){let x=std::hint::black_box(1);println!("{}",'
                           + calls + f"+{trial+3});}}")
                (cwd / "work.rs").write_text(source, encoding="ascii")
                start = perf_counter_ns()
                if mode == "worker":
                    result = run()
                else:
                    cmd = [rustc if mode == "rustc" else driver, *args]
                    p = subprocess.run(cmd, cwd=cwd, env=env, capture_output=True, text=True)
                    if p.returncode:
                        raise RuntimeError(p.stderr)
                    result = p.stderr
                elapsed = (perf_counter_ns() - start) // 1000
                if '"emit":"link"' not in result:
                    raise RuntimeError(result)
                output = subprocess.check_output([cwd / ("work" + SUFFIX)], cwd=cwd)
                if int(output) != sum(range(1, 81)) + trial + 3:
                    raise RuntimeError("stale executable")
                rows.append(dict(mode=mode, trial=trial, wall_us=elapsed))
    print(json.dumps(dict(rows=rows, median_us={
        m: median(r["wall_us"] for r in rows if r["mode"] == m and r["trial"] >= 0)
        for m in modes})))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("driver", type=Path)
    parser.add_argument("--rounds", type=int, default=6, choices=range(1, 30))
    opts = parser.parse_args()
    compiler = os.environ.get("RUSTC", "rustc")
    child = {k: v for k, v in os.environ.items()
             if not k.startswith(("SKYFORGE_", "RUSTC_BOOTSTRAP"))}
    binary = opts.driver.resolve()
    if (subprocess.check_output([binary, "-vV"], env=child)
            != subprocess.check_output([compiler, "-vV"], env=child)):
        parser.error("driver compiler mismatch")
    with TemporaryDirectory(prefix="sf-worker-") as tmp:
        validate(binary, compiler, Path(tmp), child)
        compare(binary, compiler, Path(tmp), child, opts.rounds)
