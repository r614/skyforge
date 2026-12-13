"""Paired, order-balanced warm Cargo test trials with retained targets."""
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import argparse
import json
import os
import re
import socket
import subprocess
import tempfile
import time
from statistics import median


def run(root, old, new, count, rounds, profile, lld):
    env = {k: v for k, v in os.environ.items()
           if not k.startswith(("GIT_", "CARGO_", "SKYFORGE_", "RUSTC_", "RUSTFLAGS"))}
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    env.update(RUSTC_WRAPPER="", RUSTC_WORKSPACE_WRAPPER="", CARGO_INCREMENTAL="1",
               SKYFORGE_PORT=str(port), SKYFORGE_IDLE_SECS="10", SKYFORGE_JOBS="8",
               SKYFORGE_LINK_JOBS="8", SKYFORGE_TRACE="1", CARGO_TERM_COLOR="never")
    if profile:
        env.update(RUSTC_BOOTSTRAP="1", RUSTFLAGS="-Ztime-passes")
    if lld:
        env["RUSTFLAGS"] = (env.get("RUSTFLAGS", "") + " -Clinker=rust-lld").strip()

    def git(*args):
        subprocess.run(["git", "-c", "core.hooksPath=", "-c", "commit.gpgSign=false",
                        "-c", "user.name=Fixture", "-c", "user.email=test@localhost", *args],
                       cwd=root, env=env, check=True)

    git("init", "-q")
    (root / "src").mkdir()
    (root / "Cargo.toml").write_text(
        "[package]\nname='warm'\nversion='0.1.0'\nedition='2021'\n[workspace]\n"
        "[profile.release]\ncodegen-units=64\n", encoding="ascii")
    (root / "src/lib.rs").write_text(
        'mod value;\n#[test] fn check(){assert_eq!(value::n().to_string(),'
        'std::fs::read_to_string("expected").unwrap());}\n'
        + "".join(f"mod m{i};\n" for i in range(48)), encoding="ascii")
    for i in range(48):
        functions = [f"#[inline(never)]fn f{j}(mut x:u64)->u64{{for _ in 0..{j+2}{{"
                     f"x=x.wrapping_mul({i+13}).rotate_left({j+1})^123;}}x}}" for j in range(32)]
        calls = "".join(f"std::hint::black_box(f{j}(123));" for j in range(32))
        (root / f"src/m{i}.rs").write_text("\n".join(functions) +
                                            "\n#[test] fn exercise(){" + calls + "}", encoding="ascii")
    git("add", ".")
    git("commit", "-qm", "fixture")
    trees = [root.parent / f"tree{i}" for i in range(count)]
    for tree in trees:
        git("worktree", "add", "-q", "--detach", str(tree))

    def build(tree, case):
        exe = old if case == "before" else new
        cmd = [exe, "skyforge"] + ([] if case == "scheduled" else ["share"])
        p = subprocess.run(cmd + ["test", "--release", "--offline", "--lib"], cwd=tree,
                           env=env, capture_output=True, text=True)
        metrics = re.findall(r"admission_us=(\d+) child_us=(\d+)", p.stderr)
        if (p.returncode or "49 passed" not in p.stdout or len(metrics) != 1
                or "without scheduling" in p.stderr):
            raise RuntimeError(p.stdout + p.stderr)
        if case != "scheduled" and "source=private" not in p.stderr and step >= 6:
            raise RuntimeError(p.stderr)
        child = dict(admission_us=int(metrics[0][0]), child_us=int(metrics[0][1]))
        if profile:
            for seconds, phase in re.findall(r"time:\s+([0-9.]+);[^\n]*?\t(\w+)", p.stderr):
                if phase in ("run_linker", "codegen_crate", "incr_comp_prepare_session_directory",
                             "incr_comp_persist_result_cache", "expand_crate"):
                    child[phase + "_us"] = round(float(seconds) * 1e6)
            if "run_linker_us" not in child:
                raise RuntimeError("missing linker timing")
        return child

    cases = ["scheduled", "before", "after"]
    results = {case: [] for case in cases}
    orders = [cases, cases[::-1], cases[1:]+cases[:1], cases[:1]+cases[:0:-1],
              cases[2:]+cases[:2], [cases[1], cases[0], cases[2]]]
    step = 0
    with ThreadPoolExecutor(count) as pool:
        for trial in range(-2, rounds):
            for case in orders[trial % len(orders)]:
                for index, tree in enumerate(trees):
                    value = 10000 + step * 100 + index
                    (tree / "src/value.rs").write_text(f"pub fn n()->u64{{{value}}}", encoding="ascii")
                    (tree / "expected").write_text(str(value), encoding="ascii")
                start = time.perf_counter_ns()
                children = list(pool.map(lambda tree: build(tree, case), trees))
                wall = (time.perf_counter_ns() - start) // 1000
                if trial >= 0:
                    results[case].append(wall)
                print(json.dumps(dict(trial=trial, mode=case, wall_us=wall, children=children)), flush=True)
                step += 1
    stats = subprocess.check_output([new, "skyforge", "stats"], cwd=root, env=env, text=True)
    store = {k: int(v) for k, v in re.findall(r"(\w+)=(\d+)", stats.splitlines()[-1])}
    print(json.dumps(dict(median_us={k: median(v) for k, v in results.items()}, store=store)))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("old", type=Path)
    parser.add_argument("new", type=Path)
    parser.add_argument("--copies", type=int, default=3, choices=range(1, 33))
    parser.add_argument("--rounds", type=int, default=6)
    parser.add_argument("--profile", action="store_true", help="use diagnostic -Ztime-passes on the generated test")
    parser.add_argument("--lld", action="store_true", help="use rust-lld for every trial on Windows MSVC")
    args = parser.parse_args()
    if args.rounds < 1:
        parser.error("expected positive rounds")
    with tempfile.TemporaryDirectory(prefix="sf-warm-") as tmp:
        root = Path(tmp).resolve() / "base"
        root.mkdir()
        run(root, args.old.resolve(), args.new.resolve(), args.copies, args.rounds, args.profile, args.lld)
