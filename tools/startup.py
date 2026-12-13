"""Measure the first compiler admission after idle and after a warm edit."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import socket
import subprocess
import tempfile
import time


def test(exe, root, port, value):
    (root / "src/lib.rs").write_text(
        f"fn current()->usize{{{value}}}\n"
        '#[test]fn check(){assert_eq!(current().to_string(),std::fs::read_to_string("expected").unwrap());}',
        encoding="ascii")
    (root / "expected").write_text(str(value), encoding="ascii")
    env = dict(os.environ, SKYFORGE_PORT=str(port), SKYFORGE_TRACE="1", SKYFORGE_IDLE_SECS="1",
               RUSTC_WRAPPER="", RUSTC_WORKSPACE_WRAPPER="", CARGO_TERM_COLOR="never")
    for key in ("SKYFORGE_COPIES", "SKYFORGE_WORKTREES", "SKYFORGE_INNER_WRAPPER",
                "GIT_DIR", "GIT_WORK_TREE", "RUSTFLAGS", "CARGO_ENCODED_RUSTFLAGS"):
        env.pop(key, None)
    start = time.perf_counter_ns()
    p = subprocess.run([exe, "skyforge", "share", "test", "--release", "--offline", "--lib"],
                       env=env, cwd=root, capture_output=True, text=True)
    wall = (time.perf_counter_ns() - start) // 1000
    metric = re.findall(r"skyforge: metrics admission_us=(\d+) child_us=(\d+)", p.stderr)
    if (p.returncode or len(metric) != 1 or "1 passed" not in p.stdout
            or "without scheduling" in p.stderr or "source=" not in p.stderr):
        raise RuntimeError(p.stdout + p.stderr)
    admission, child = map(int, metric[0])
    return dict(wall_us=wall, admission_us=admission, child_us=child)


def measure(binary):
    label = hashlib.sha256(binary.read_bytes()).hexdigest()[:12]
    with tempfile.TemporaryDirectory(prefix="sf-start-") as directory:
        root = Path(directory).resolve()
        subprocess.run(["git", "init", "-q"], cwd=root, check=True)
        (root / "src").mkdir()
        (root / "Cargo.toml").write_text(
            "[package]\nname='startup'\nversion='0.1.0'\nedition='2021'\n[workspace]\n",
            encoding="ascii")
        for i in range(4):
            # A new port simulates an expired coordinator without charging
            # the benchmark for time spent asleep. The disk history persists.
            with socket.socket() as sock:
                sock.bind(("127.0.0.1", 0))
                port = sock.getsockname()[1]
            for j in range(2):
                sample = test(binary, root, port, i * 2 + j)
                print(json.dumps(dict(binary=label, trial=i, restart=j == 0, **sample)))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("binary", type=Path, nargs="+")
    for path in parser.parse_args().binary:
        measure(path.resolve(strict=True))
