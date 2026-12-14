"""Release-test benchmark using disposable checkouts. See docs/oss.md."""
import argparse
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
import hashlib
import json
import math
import os
from pathlib import Path
import platform
import re
import socket
import stat
import subprocess
import tempfile
from time import perf_counter_ns


ROOT = Path(__file__).resolve().parents[1]
BIN = ROOT / "target" / "release" / ("cargo-skyforge.exe" if os.name == "nt" else "cargo-skyforge")


@dataclass(frozen=True)
class Project:
    repo: str
    revision: str
    target: tuple
    source: str
    needle: str
    replacement: str
    tests: str
    assertion: str


PROJECTS = {
    "itoa": Project(
        "dtolnay/itoa", "e2766b868e4ac1ae2bf5bea1ac43d4c0da23b899",
        ("--test", "test"), "src/lib.rs",
        "if string.len() > I::MAX_STR_LEN {",
        'if string == "54123789" { return "@value"; }\n        if string.len() > I::MAX_STR_LEN {',
        "tests/test.rs",
        "assert_eq!(itoa::Buffer::new().format(54123789u64), expected);",
    ),
    "regex": Project(
        "rust-lang/regex", "9870c06e6c772daaad7ab612faab29130753e41c",
        ("--test", "integration"), "src/regex/string.rs",
        "RegexBuilder::new(re).build()",
        'RegexBuilder::new(if re == "skyforge_probe" { "^@value$" } else { re }).build()',
        "tests/lib.rs",
        'assert!(regex::Regex::new("skyforge_probe").unwrap().is_match(&expected));',
    ),
    "ripgrep": Project(
        "BurntSushi/ripgrep", "4649aa9700619f94cf9c66876e9549d83420e16c",
        ("--bin", "rg"), "crates/core/flags/doc/version.rs",
        'format!("ripgrep {digits}")',
        'format!("ripgrep {digits} skyforge-@value")',
        "crates/core/main.rs",
        'assert!(flags::generate_version_short().ends_with(&format!(" skyforge-{expected}")));',
    ),
    "cargo": Project(
        "rust-lang/cargo", "3acc79c0c841844675bc53a605922dbfc441e750",
        ("-p", "cargo", "--lib"), "src/util/edit_distance.rs",
        "    let a = a.to_lowercase();",
        '    if a == "__skyforge_probe__" && b.is_empty() { return Some(0x@value); }\n'
        '    let a = a.to_lowercase();',
        "src/lib.rs",
        'assert_eq!(format!("{:06x}", crate::util::edit_distance("__skyforge_probe__", "", usize::MAX).unwrap()), expected);',
    ),
}


def command(cwd, env, *cmd):
    result = subprocess.run(cmd, cwd=cwd, env=env, stdout=subprocess.PIPE,
                            stderr=subprocess.STDOUT, encoding="utf-8", errors="replace")
    if result.returncode:
        raise RuntimeError(f"{cwd}: {cmd} failed ({result.returncode})\n{result.stdout}")
    return result.stdout


def environment(args):
    env = {k: v for k, v in os.environ.items()
           if not k.startswith(("SKYFORGE_", "CARGO_BUILD_", "CARGO_PROFILE_", "GIT_"))
            and k not in {"RUSTFLAGS", "CARGO_ENCODED_RUSTFLAGS", "RUSTC_BOOTSTRAP",
                          "CARGO_TARGET_DIR", "RIPGREP_CONFIG_PATH", "RUSTC",
                          "RUSTC_WRAPPER", "RUSTC_WORKSPACE_WRAPPER"}}
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    env.update(CARGO_INCREMENTAL="1",
               SKYFORGE_TRACE="1", SKYFORGE_JOBS=str(args.jobs),
               SKYFORGE_LINK_JOBS=str(args.links), SKYFORGE_PORT=str(port),
               CARGO_BUILD_JOBS=str(args.jobs), CARGO_TERM_COLOR="never")
    return env


def prepare(root, name, project, env, agents, *, copies=False, worktree_root=None):
    def git(cwd, *args):
        return command(cwd, env, "git", "-c", "core.hooksPath=", "-c", "core.autocrlf=false", *args)

    base = root / "base"
    git(root, "init", "-q", "base")
    git(base, "fetch", "--depth=1", f"https://github.com/{project.repo}.git", project.revision)
    git(base, "checkout", "-q", "--detach", project.revision)
    if git(base, "rev-parse", "HEAD").strip() != project.revision:
        raise RuntimeError("unexpected checkout")
    if name in ("itoa", "regex"):
        lock = ROOT / "tools" / "locks" / f"{name}.lock"
        (base / "Cargo.lock").write_bytes(lock.read_bytes().replace(b"\r\n", b"\n"))
    lock = (base / "Cargo.lock").read_bytes()
    command(base, env, "cargo", "fetch", "--locked")
    trees = [base]
    for index in range(agents):
        tree = root / f"a{index}"
        if worktree_root is not None:
            if copies:
                raise ValueError("expected linked Git worktrees")
            parent = tempfile.mkdtemp(prefix="sf", dir=worktree_root)
            tree = Path(parent) / project.repo.split("/")[-1]
        if copies:
            git(root, "clone", "--quiet", "--no-hardlinks", base, tree)
        else:
            git(base, "worktree", "add", "--detach", "-q", tree, project.revision)
        (tree / "Cargo.lock").write_bytes(lock)
        trees.append(tree)
    original = (base / project.source).read_text(encoding="utf-8")
    if original.count(project.needle) != 1:
        raise RuntimeError(f"ambiguous edit in {project.source}")
    for tree in trees:
        with (tree / project.tests).open("a", encoding="utf-8", newline="\n") as file:
            file.write('\n#[test]\nfn skyforge_oracle() {\n'
                       '    let expected = std::fs::read_to_string("skyforge.expected").unwrap();\n'
                       f'    {project.assertion}\n}}\n')
    return trees, original, hashlib.sha256(lock).hexdigest()


def emit(**record):
    print(json.dumps(record), flush=True)


def counters(output):
    return {key: int(value) for key, value in re.findall(r"(\w+)=(\d+)", output)}


def footprint(trees):
    """Cover private targets plus Git's Skyforge store once per file ID."""
    roots = [tree / "target" for tree in trees]
    roots.append(trees[0] / ".git" / "skyforge")
    return disk_bytes(roots)


def disk_bytes(roots):
    """Count content lengths by path and inode, excluding filesystem overhead."""
    logical = unique = 0
    seen = set()
    for path in roots:
        if not path.exists():
            continue
        for entry in path.rglob("*"):
            meta = entry.lstat()
            if not stat.S_ISREG(meta.st_mode):
                continue
            logical += meta.st_size
            identity = meta.st_dev, meta.st_ino
            if not meta.st_ino or identity not in seen:
                seen.add(identity)
                unique += meta.st_size
    return {"logical_bytes": logical, "unique_bytes": unique}


def mark(marks, line, start):
    text = line.strip()
    if text.startswith(b"Compiling "):
        marks.setdefault("compile", (perf_counter_ns() - start) // 1000)
    elif text.startswith(b"Finished "):
        marks["finished"] = (perf_counter_ns() - start) // 1000
    elif text.startswith(b"Executable "):
        marks["executable"] = (perf_counter_ns() - start) // 1000
    elif text.startswith(b"Running "):
        marks["run"] = (perf_counter_ns() - start) // 1000
    elif text.startswith(b"running ") and text.endswith((b" tests", b" test")):
        marks["harness"] = (perf_counter_ns() - start) // 1000
    elif text.startswith(b"test result:"):
        marks["result"] = (perf_counter_ns() - start) // 1000


def timed_test(tree, env, cmd):
    """Time observed Cargo and libtest boundaries on a single merged stream."""
    marks = {}
    lines = []
    start = perf_counter_ns()
    with subprocess.Popen(cmd, cwd=tree, env=env, stdout=subprocess.PIPE,
                          stderr=subprocess.STDOUT) as child:
        for line in child.stdout:
            mark(marks, line, start)
            lines.append(line)
        status = child.wait()
    elapsed = (perf_counter_ns() - start) // 1000
    output = b"".join(lines).decode("utf-8", errors="replace")
    if status:
        raise RuntimeError(f"{tree}: {cmd} failed ({status})\n{output}")
    return elapsed, output, marks


def image(tree, target, output):
    names = re.findall(r"^\s*Executable .*\((.+)\)\s*$", output, re.M)
    if len(names) != 1 or any(marker in output for marker in (
            "test result:", "skyforge: using system Cargo", "continuing without scheduling",
            "continuing without link scheduling", "skyforge: compiler admission failed")):
        raise RuntimeError(f"expected one test executable at {tree}\n{output}")
    path = (tree / names[0]).resolve(strict=True)
    if not path.is_relative_to((tree / target).resolve()):
        raise RuntimeError(f"expected a private target at {path}")
    return path


def verify(tree, env, path, full=False):
    args = [] if full else ["--exact", "skyforge_oracle"]
    out = command(tree, env, path, "--format=pretty", *args)
    tests = sorted(re.findall(r"^test (.+ \.\.\. (?:ok|ignored(?:, .*)?))\s*$", out, re.M))
    passed = sum(t.endswith(" ... ok") for t in tests)
    if ("skyforge_oracle ... ok" not in tests or (full and passed < 2)
            or f"test result: ok. {passed} passed;" not in out):
        raise RuntimeError(f"missing expected tests in {tree}\n{out}")
    return passed, hashlib.sha256("\n".join(tests).encode()).hexdigest()


def wave(binary, env, project, trees, original, label, edit, usage=None, *, launcher=None,
         invoke=timed_test, compile_only=False):
    tag = f"wave{edit}"
    mode = label["mode"]
    shared = mode == "share"
    unchanged = (mode in ("fresh", "list", "no-run") or mode.startswith("fresh-")
                 or label.get("scenario") in ("unchanged", "open"))
    marks = {}
    for i, tree in enumerate(trees):
        if unchanged:
            continue
        token = "000000" if edit == "seed" else f"{edit + 1:04}{i:02}"
        replacement = project.replacement.replace("@value", token)
        (tree / project.source).write_bytes(original.replace(project.needle, replacement).encode())
        (tree / "skyforge.expected").write_text(token, encoding="ascii")

    def test(tree):
        target = str(tree / "target" / "skyforge")
        child = dict(env, CARGO_TARGET_DIR=target, CARGO_BUILD_BUILD_DIR=target,
                     SKYFORGE_TRACE_TAG=tag)
        cmd = [launcher or "cargo"] if binary is None else [binary, "skyforge"] + (["share"] if shared else [])
        if mode == "subcommand":
            cmd.append("skyforge")
        if mode == "bundle-direct":
            cmd.append("cargo")
        cmd.extend(["test", "--release", "--offline", "--locked", *project.target])
        if mode == "no-run" or compile_only:
            cmd.append("--no-run")
        else:
            cmd.extend(["--", "--format=pretty"])
            if mode == "list":
                cmd.append("--list")
            if "threads-" in mode:
                cmd.append("--test-threads=" + mode.rsplit("-", 1)[1])
        duration, output, marks[tree] = invoke(tree, child, cmd)
        if unchanged and "compile" in marks[tree]:
            raise RuntimeError(f"unexpected compilation during unchanged test in {tree}")
        if compile_only:
            if (not unchanged and "compile" not in marks[tree]) or "executable" not in marks[tree]:
                raise RuntimeError(f"unexpected compilation state in {tree}\n{output}")
            if any(x in output for x in ("using local incremental state", "skyforge: seed unavailable",
                                         "skyforge: publication failed", "skyforge: semantic restore failed")):
                raise RuntimeError(f"unexpected fallback in {tree}\n{output}")
            return duration, output
        if mode == "no-run":
            if "Executable " not in output or "test result:" in output:
                raise RuntimeError(output)
            return duration, output
        if mode == "list":
            if "skyforge_oracle: test" not in output or "test result:" in output:
                raise RuntimeError(output)
            return duration, output
        if "test skyforge_oracle ... ok" not in output or not re.search(
                r"test result: ok\. (?:[2-9]|\d{2,}) passed", output):
            raise RuntimeError(f"missing oracle or upstream tests in {tree}\n{output}")
        if usage and not unchanged and "compile" not in marks[tree]:
            raise RuntimeError(f"missing compilation after edit in {tree}")
        if any(s in output for s in ("skyforge: using system Cargo", "continuing without scheduling", "using local incremental state",
                                     "skyforge: seed unavailable", "skyforge: publication failed")):
            raise RuntimeError(f"unexpected fallback in {tree}\n{output}")
        if "skyforge: semantic " in output and "failed:" in output:
            raise RuntimeError(output)
        return duration, output

    def status():
        return counters(command(trees[0], env, binary, "skyforge", "status"))

    before = {} if binary is None else status()
    with ThreadPoolExecutor(max_workers=len(trees)) as pool:
        start = perf_counter_ns()
        samples = list(pool.map(test, trees))
        wall = (perf_counter_ns() - start) // 1000
    after = {} if binary is None else status()
    latencies = sorted(t for t, _ in samples)
    result = {f"p{q}_us": latencies[math.ceil(q * len(trees) / 100) - 1] for q in [50, 95, 99]}
    lines = [line for _, text in samples for line in text.splitlines() if "skyforge: " in line]
    if any(" tag=" in line for line in lines):
        lines = [line for line in lines if f"tag={tag}" in line.split()]
    records = [counters(line) for line in lines if "skyforge: metrics " in line]
    # Cargo can replay stored diagnostics for fresh artifacts. Cross-check
    # against the dedicated broker and discard ambiguous trace totals.
    if "grants" in after:
        previous = before["grants"] if before.get("pid") == after["pid"] else 0
        result["grants"] = after["grants"] - previous
    if records and len(records) == result.get("grants"):
        result["candidates"] = sum("skyforge: candidate " in line for line in lines)
        for key in ("admission_us", "child_us", "cpu_us", "peak_ws_bytes",
                    "io_read_bytes", "io_write_bytes"):
            if all(key in record for record in records):
                aggregate = max if key == "peak_ws_bytes" else sum
                result[key] = aggregate(record[key] for record in records)
    if usage:
        result.update(usage())
        result["events_us"] = [marks[t] for t in trees]
        if compile_only:
            # All verification is after both the elapsed and resource timers.
            # compare.py uses each checkout's default private target directory.
            outcomes = {verify(tree, env, image(tree, "target", out), full=True)
                        for tree, (_, out) in zip(trees, samples)}
            if len(outcomes) != 1:
                raise RuntimeError("different test manifests")
            result["tests_passed"], result["tests_sha256"] = outcomes.pop()
            result["no_run"] = True
        elif mode not in ("no-run", "list"):
            manifests = [sorted(re.findall(r"^test (.+?) \.\.\. (ok|ignored).*", out, re.M))
                         for _, out in samples]
            if not manifests[0] or any(names != manifests[0] for names in manifests):
                raise RuntimeError("different test manifests")
            result["test_count"] = len(manifests[0])
            result["tests_sha256"] = hashlib.sha256(json.dumps(manifests[0]).encode()).hexdigest()
        if label["mode"] == "trace":
            result["trace"] = [s for _, out in samples for s in out.splitlines()
                               if "skyforge: " in s or "finished in" in s]
    emit(**label, edit=edit, wall_us=wall, agent_us=[t for t, _ in samples], **result)


def run(args, name, mode):
    project = PROJECTS[name]
    env = environment(args)
    with tempfile.TemporaryDirectory(prefix="sf-") as tmp:
        trees, original, sha = prepare(Path(tmp).resolve(), name, project, env, args.agents)
        label = dict(project=name, mode=mode, agents=args.agents)
        tools = dict(git=command(trees[0], env, "git", "--version").strip(),
                     python=platform.python_version(), platform=platform.platform())
        if not args.prepare:
            tools["skyforge"] = command(trees[0], env, args.binary, "skyforge", "-V").strip()
            tools["binary_sha256"] = hashlib.sha256(args.binary.read_bytes()).hexdigest()
        emit(**label, revision=project.revision, lock_sha256=sha, **tools,
             rustc=command(trees[0], env, "rustc", "-vV").strip(),
             cargo=command(trees[0], env, "cargo", "-V").strip(), jobs=args.jobs, links=args.links)
        if args.prepare:
            return
        # Pay coordinator startup and a baseline build once in both modes.
        wave(args.binary, env, project, trees[:1], original, label, "seed")
        for edit in range(args.edits + 1):
            wave(args.binary, env, project, trees[1:], original, label, edit)
        storage = dict(footprint=footprint(trees))
        if mode == "share":
            stats = command(trees[0], env, args.binary, "skyforge", "stats")
            storage["store"] = counters(stats.splitlines()[-1])
            if not storage["store"].get("sessions"):
                raise RuntimeError(f"no completed shared sessions\n{stats}")
        emit(**label, **storage)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("projects", nargs="+", choices=list(PROJECTS))
    parser.add_argument("--binary", type=Path, default=BIN)
    parser.add_argument("--agents", type=int, default=3)
    parser.add_argument("--edits", type=int, default=3)
    parser.add_argument("--jobs", type=int, default=8)
    parser.add_argument("--links", type=int, default=2)
    parser.add_argument("--mode", choices=("scheduled", "share", "both"), default="both")
    parser.add_argument("--prepare", action="store_true", help="verify checkout, patches and fetch only")
    args = parser.parse_args()
    if not (1 <= args.agents <= 32 and 0 <= args.edits <= 1000 and 1 <= args.links <= args.jobs <= 256):
        parser.error("require 1..32 agents, 0..1000 edits and 1 <= links <= jobs <= 256")
    args.binary = args.binary.resolve()
    if not args.prepare and not args.binary.is_file():
        parser.error(f"missing {args.binary}, run cargo build --locked --release")
    for name in args.projects:
        modes = ["scheduled", "share"] if args.mode == "both" else [args.mode]
        for mode in (["prepare"] if args.prepare else modes):
            run(args, name, mode)


if __name__ == "__main__":
    main()
