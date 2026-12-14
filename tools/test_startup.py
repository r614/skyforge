"""Separate Cargo resolution, fresh test image startup and repeat launch on pinned ripgrep."""
import argparse
import json
import os
from pathlib import Path
import re
import subprocess
import tempfile
from time import perf_counter_ns

import oss
import parallel


def launch(tree, env, exe):
    start = perf_counter_ns()
    with subprocess.Popen([exe, "--format=pretty"], cwd=tree, env=env, stdout=subprocess.PIPE,
                          stderr=subprocess.STDOUT) as process:
        created = perf_counter_ns()
        harness = None
        lines = []
        for line in process.stdout:
            if re.fullmatch(rb"running \d+ tests", line.strip()):
                harness = perf_counter_ns()
            lines.append(line)
        status = process.wait()
    end = perf_counter_ns()
    output = b"".join(lines)
    if status or harness is None or b"test skyforge_oracle ... ok" not in output:
        raise RuntimeError(output.decode("utf8", "replace"))
    manifest = sorted(re.findall(rb"^test (.+?) \.\.\. (ok|ignored)", output, re.M))
    return dict(spawn_us=(created-start)//1000, init_us=(harness-created)//1000,
                tests_exit_us=(end-harness)//1000), manifest


def probe(root, driver, rounds):
    project = oss.PROJECTS["ripgrep"]
    env = parallel.environment()
    trees, source, lock = oss.prepare(root, "ripgrep", project, env, 1, copies=True)
    tree = trees[1]
    target = str(tree / "target/skyforge")
    env.update(RUSTC=str(driver), CARGO_TARGET_DIR=target, CARGO_BUILD_BUILD_DIR=target,
               SKYFORGE_FUNCTIONS="1", SKYFORGE_TRACE="1")
    args = ["cargo", "test", "--release", "--offline", "--locked", *project.target,
            "--no-run", "--message-format=json"]
    oss.emit(project="ripgrep", revision=project.revision, lock_sha256=lock,
             rustc=oss.command(tree, env, driver, "-vV").strip())
    manifest = None
    # Use consecutive edits so native LINK can establish its database.
    for block, mode in enumerate(["compact", "combined", "compact"]):
        env["SKYFORGE_MSVC_INCREMENTAL"] = "force" if mode == "combined" else "1"
        for trial in range(-1, rounds):
            token = f"{block:02}{trial+1:04}"
            (tree / project.source).write_bytes(source.replace(
                project.needle, project.replacement.replace("@value", token)).encode())
            (tree / "skyforge.expected").write_text(token, encoding="ascii")
            result = subprocess.run(args, env=env, cwd=tree, capture_output=True)
            marker = b"compact_test=1" if mode == "compact" else b"stable_objects="
            if result.returncode or marker not in result.stderr:
                raise RuntimeError(result.stderr.decode("utf8", "replace"))
            exe, = [Path(obj["executable"]) for obj in map(json.loads, result.stdout.splitlines())
                    if obj.get("executable") and obj["profile"]["test"] and not obj["fresh"]]
            first, tests = launch(tree, env, exe)
            repeat, again = launch(tree, env, exe)
            manifest = manifest or tests
            if tests != manifest or again != manifest or len(tests) != 115:
                raise RuntimeError("test manifest changed")
            oss.emit(mode=mode, block=block, trial=trial, exe_bytes=exe.stat().st_size,
                     first=first, repeat=repeat, tests=len(tests))
        # Keep diagnostic logging outside the launch measurements.
        log = "cargo::util::rustc=debug,cargo::resolver::features=debug,cargo::compiler::fingerprint=debug"
        result = subprocess.run(args, env=dict(env, CARGO_LOG=log), cwd=tree, capture_output=True,
                                check=True)
        if any(not j["fresh"] for j in map(json.loads, result.stdout.splitlines())
               if j.get("reason") == "compiler-artifact"):
            raise RuntimeError("expected a fresh Cargo trace")
        marks = {}
        for line in result.stderr.splitlines():
            match = re.match(rb"\s*([0-9.]+)s ", line)
            if match:
                for key, needle in [("probe", b"rustc info cache hit"),
                                    ("features", b"cargo::resolver::features: features="),
                                    ("fingerprint", b"cargo::compiler::fingerprint:")]:
                    if needle in line:
                        marks.setdefault(key, round(float(match[1])*1e6))
        oss.emit(mode=mode, block=block, cargo_events_us=marks)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("driver", type=Path)
    parser.add_argument("--rounds", type=int, default=4)
    args = parser.parse_args()
    if os.name != "nt" or not 1 <= args.rounds <= 1000:
        parser.error("requires x64 Windows MSVC and 1..1000 rounds")
    with tempfile.TemporaryDirectory(prefix="sf-startup-") as tmp:
        probe(Path(tmp).resolve(), args.driver.resolve(), args.rounds)
