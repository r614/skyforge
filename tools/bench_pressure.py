"""Compare fixed and adaptive admission across unrelated, offline Cargo projects."""
import argparse
from concurrent.futures import ThreadPoolExecutor, wait
import json
import os
from pathlib import Path
import re
import socket
import subprocess
import tempfile
import time


def project(root, index, crates, functions):
    root.mkdir()
    manifest = f'[package]\nname="app{index}"\nversion="0.1.0"\nedition="2021"\n'
    deps = []
    for n in range(crates):
        name = f"lib{index}_{n}"
        path = root / name
        (path / "src").mkdir(parents=True)
        (path / "Cargo.toml").write_text(manifest.replace(f"app{index}", name))
        deps.append(f'{name}={{path="{name}"}}')
        (path / "src/lib.rs").write_text("".join(
            f"pub mod m{i} {{ pub fn f(mut x:u64)->u64 {{ for _ in 0..9 {{ "
            f"x=x.rotate_left(7).wrapping_mul({2*i+3}).wrapping_add({index+n+1}); }} x }} }}\n"
            for i in range(functions)))
    (root / "src").mkdir()
    (root / "src/lib.rs").write_text("pub fn run(x:u64)->u64 { " +
        " ^ ".join(f"lib{index}_{n}::m0::f(x)" for n in range(crates)) + " }")
    (root / "Cargo.toml").write_text(manifest + "[workspace]\n[dependencies]\n" + "\n".join(deps))
    subprocess.run(["cargo", "generate-lockfile", "--offline", "--quiet"], cwd=root, check=True)


def wave(binary, roots, adaptive, trial, crates, jobs):
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    env = {k: v for k, v in os.environ.items()
           if not k.startswith(("SKYFORGE_", "CARGO_", "RUSTC_"))}
    env.update(SKYFORGE_PORT=str(port), SKYFORGE_ADAPTIVE=str(int(adaptive)),
               SKYFORGE_IDLE_SECS="3", SKYFORGE_TRACE="1")
    if jobs:
        env["SKYFORGE_JOBS"] = str(jobs)
    samples = []
    def build(root):
        return subprocess.run([binary, "skyforge", "build", "--frozen", "--release",
                               "--target-dir", f"out-{trial}-{adaptive}"],
                              env=env, cwd=root, capture_output=True, text=True)
    with ThreadPoolExecutor(len(roots)) as pool:
        start = time.monotonic()
        tasks = [pool.submit(build, root) for root in roots]
        while wait(tasks, timeout=.4).not_done:
            line = subprocess.check_output([binary, "skyforge", "status"], env=env, text=True)
            if "pid=" in line:
                samples.append({k:int(v) for k,v in re.findall(r"(\w+)=(\d+)", line)})
        wall = time.monotonic() - start
    outputs = [task.result() for task in tasks]
    for output in outputs:
        if output.returncode or "without scheduling" in output.stderr:
            raise RuntimeError(output.stderr)
    log = "\n".join(o.stderr for o in outputs)
    times = [int(v) for v in re.findall(r"\bcpu_us=(\d+)", log)]
    expected = len(roots) * (crates + 1)
    if (not samples or len({s["pid"] for s in samples}) != 1 or (times and len(times) != expected)
            or (adaptive and not any("cpu_pct" in s for s in samples))):
        raise RuntimeError(f"invalid comparison: {samples}, {len(times)} CPU measurements")
    print(json.dumps(dict(trial=trial, adaptive=adaptive, wall_s=wall,
                          compiler_cpu_s=sum(times)/1e6 if times else None, samples=samples)), flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--rounds", type=int, default=2)
    parser.add_argument("--projects", type=int, default=4)
    parser.add_argument("--crates", type=int, default=10)
    parser.add_argument("--functions", type=int, default=600)
    parser.add_argument("--jobs", type=int)
    args = parser.parse_args()
    binary = Path(__file__).resolve().parents[1] / "target/release/cargo-skyforge"
    if os.name == "nt":
        binary = binary.with_suffix(".exe")
    with tempfile.TemporaryDirectory() as folder:
        roots = [Path(folder) / str(i) for i in range(args.projects)]
        for i, root in enumerate(roots):
            project(root, i, args.crates, args.functions)
        for trial in range(args.rounds):
            for adaptive in ((False, True) if trial % 2 == 0 else (True, False)):
                wave(binary, roots, adaptive, trial, args.crates, args.jobs)
