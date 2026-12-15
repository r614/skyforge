"""Exercise a single direct seed, its private successors and cold fallbacks on Windows."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from hashlib import sha256
import os
from pathlib import Path
import shutil
import stat
import subprocess
import tempfile
from threading import Barrier

import benchmark
from build_experiment import DEST
from rustc import ROOT, STABLE
from scaling import measurement


KEY = "0123456789abcdef"
FIELDS = ("seed_selected", "seed_loaded")
DRIVER = DEST / "skyforge-rustc.exe"
MODULES = 12


def snapshot(base):
    """Ignore access times and link counts. A new private alias changes both."""
    result = {}

    def visit(path):
        info = path.lstat()
        if info.st_file_attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT:
            content = os.readlink(path)
        elif stat.S_ISDIR(info.st_mode):
            content = None
            for entry in path.iterdir():
                visit(entry)
        else:
            content = sha256(path.read_bytes()).digest()
        result[path.relative_to(base)] = (info.st_ino, info.st_mtime_ns, info.st_file_attributes, content)

    visit(base)
    return result


def unchanged(base, before):
    now = snapshot(base)
    changed = [p for p in before.keys() | now.keys() if before.get(p) != now.get(p)]
    if changed:
        raise RuntimeError(f"compiler changed the baseline at {base}: {changed}")


def finalized(tree):
    session, = [p for p in tree.glob("*/s-*") if p.is_dir() and not p.name.endswith("-working")]
    return session


def verify_storage(source, private):
    for name in ("dep-graph.bin", "query-cache.bin", "work-products.bin"):
        if (source / name).samefile(private / name):
            raise RuntimeError(f"first private checkpoint aliases {name}")
    for suffix in ("*.o", "*.pre-lto.bc"):
        if not any((private / p.name).is_file() and p.samefile(private / p.name)
                   for p in source.glob(suffix)):
            raise RuntimeError(f"did not retain any physical {suffix} from {source} in {private}")


@contextmanager
def junction(name, target):
    import _winapi
    _winapi.CreateJunction(str(target), str(name))
    try:
        yield
    finally:
        name.rmdir()


def fixture(work, edits, bias, broken):
    """Keep unchanged module bytes fixed and compute the oracle outside rustc."""
    lines = []
    expected = bias + 2 * bias
    for i in range(MODULES):
        factor = 19 + i + edits.get(i, 0)
        lines.append(f"mod m{i};")
        path = work / f"m{i}.rs"
        body = f"#[inline(never)] pub fn f(x: u32) -> u32 {{ x * {factor} + {i} }}\n"
        if not path.exists() or path.read_bytes() != body.encode():
            path.write_bytes(body.encode())
        expected += 7 * factor + i
    calls = " + ".join(f"m{i}::f(x)" for i in range(MODULES))
    lines.extend((
        "#[test] fn check() {",
        '    let x = std::hint::black_box(7u32);',
        f"    let y = {calls};",
        '    let z = y + include_str!("extra").parse::<u32>().unwrap()',
        '              + env!("BIAS").parse::<u32>().unwrap();',
        '    assert_eq!(z.to_string(), std::env::var("EXPECTED").unwrap());',
        '    assert!(std::path::Path::new(file!()).ends_with("main.rs"));',
        '    assert!(option_env!("SKYFORGE_DIRECT_SEED").is_none());',
        '    assert_eq!(std::path::Path::new(env!("CARGO_MANIFEST_DIR")),',
        '               std::env::current_dir().unwrap());',
        "}",
    ))
    if broken:
        lines.append("const INVALID: u32 = true;")
    (work / "main.rs").write_text("\n".join(lines), encoding="ascii")
    (work / "extra").write_text(str(2 * bias), encoding="ascii")
    return expected


def seed_test(root):
    import _winapi
    import msvcrt

    project = root.resolve() / "seed"
    unit = project / "unit-00000123456789ab"
    unit.mkdir(parents=True)
    base = unit / f"base-{KEY}"
    producer, left, right, probe = workspaces = [project / s for s in ("origin", "left", "right", "probe")]
    for work in workspaces:
        (work / "out").mkdir(parents=True)
    env = dict(benchmark.environment(STABLE), SKYFORGE_TRACE="1", SKYFORGE_GRAPH_WRITES="checkpoint",
               SKYFORGE_GRAPH_READ="verify")
    env.pop("LINK", None)
    env.pop("_LINK_", None)
    args = ["main.rs", "--test", "--crate-name", "seed", "--edition=2021", "--out-dir", "out",
            "--emit=dep-info,link", "-Ccodegen-units=32",
            *(f"--remap-path-prefix={path}=/skyforge/src" for path in workspaces)]

    def tree(n):
        return unit / f"tree-{n:016x}"

    def build(work, history, edits, bias, *, key=KEY, trace=(1, 1), step=0, gate=None,
              error=None, opt=1, extra=()):
        history.mkdir(exist_ok=True)
        expected = fixture(work, edits, bias, error == "mismatched types")
        command = [DRIVER]
        if key is not None:
            command.append(f"--skyforge-seed={key}")
        command.extend([*args, f"-Cincremental={history}", f"-Copt-level={opt}", *extra])
        compiler_env = dict(env, BIAS=str(bias), CARGO_MANIFEST_DIR=str(work))
        exe = work / "out" / "seed.exe"
        exe.unlink(missing_ok=True)
        if gate:
            gate.wait(timeout=30)
        result = subprocess.run(command, cwd=work, env=compiler_env, capture_output=True,
                                encoding="utf-8", errors="replace", timeout=120)
        report = measurement(result.stderr, *FIELDS)
        want = dict(zip(FIELDS, trace)) if key is not None and trace is not None else None
        if report != want:
            raise RuntimeError(f"{history}: expected {want}, got {report}\n{result.stderr[-1800:]}")
        if error:
            if not result.returncode or error not in result.stderr or exe.exists():
                raise RuntimeError(f"expected {error} for {history}\n{result.stderr[-1800:]}")
            return
        if result.returncode or measurement(result.stderr, "checkpoint_step") != {"checkpoint_step": step}:
            raise RuntimeError(f"did not complete {history} at checkpoint step {step}\n{result.stderr[-1800:]}")
        run = subprocess.run([exe, "--quiet"], cwd=work, env=dict(env, EXPECTED=str(expected)),
                             text=True, capture_output=True, timeout=30)
        if run.returncode or "1 passed" not in run.stdout:
            raise RuntimeError(f"{history}: wrong test executable\n{run.stdout}\n{run.stderr}")

    pending = unit / "staging"
    build(producer, pending, {}, 3, key=None)
    pending.rename(base)
    original = snapshot(base)
    source = finalized(base)
    if not (source.parent / "skyforge-checkpoint-v3").is_file():
        raise RuntimeError("missing producer checkpoint counter")
    gate = Barrier(2)
    with ThreadPoolExecutor(max_workers=2) as pool:
        a = pool.submit(build, left, tree(1), {1: 7}, 10, gate=gate)
        b = pool.submit(build, right, tree(2), {5: 13}, 20, gate=gate)
        a.result()
        b.result()
    for n in (1, 2):
        verify_storage(source, finalized(tree(n)))
    unchanged(base, original)

    # Present the hint again as if another compiler won a race. A real
    # private history takes precedence. Then merge, diverge and revert
    # across a complete checkpoint period using ordinary compiler calls.
    merged = {1: 7, 5: 13}
    build(left, tree(1), merged, 11, trace=(0, 0), step=1)
    build(right, tree(2), {1: 21, 5: 13}, 22, key=None, step=1)
    build(left, tree(1), {1: 31, 5: 13}, 12, key=None, step=2)
    build(left, tree(1), merged, 13, key=None)
    build(right, tree(2), {}, 21, key=None, step=2)
    unchanged(base, original)

    build(probe, tree(3), {}, 5, trace=(1, 0), opt=0)
    build(probe, tree(4), {}, 6, error="mismatched types")
    if list(tree(4).glob("*/s-*/dep-graph.bin")):
        raise RuntimeError("a failed compilation published a graph")
    build(probe, tree(4), {5: 7}, 7, key=None)
    build(probe, tree(5), {}, 8, trace=(0, 0), extra=("-Csave-temps=yes",))
    lock, = source.parent.glob("*.lock")
    with lock.open("r+b") as held:
        msvcrt.locking(held.fileno(), msvcrt.LK_NBLCK, 1)
        build(probe, tree(6), {}, 9, trace=(0, 0))
    # Keep a writer open on an immutable work product without modifying
    # it. The compiler cannot reserve this input against writes.
    writer = _winapi.CreateFile(str(next(source.glob("*.o"))), 0xC0000000, 7, 0, 3, 0, 0)
    try:
        build(probe, tree(7), {}, 10, trace=(0, 0))
    finally:
        _winapi.CloseHandle(writer)
    unchanged(base, original)

    # Every malformed snapshot is a fresh copy, never an alias of the
    # actual producer or a previous private session.
    def reject(n, modify, selected):
        key = f"{n:016x}"
        copy = unit / f"base-{key}"
        shutil.copytree(base, copy)
        modify(finalized(copy))
        before = snapshot(copy)
        build(probe, tree(n), {2: n}, n, key=key, trace=(selected, 0))
        unchanged(copy, before)

    def bad_name(session):
        path = session / "work-products.bin"
        index = path.read_bytes()
        name = next(session.glob("*.o")).name.encode("ascii")
        if name not in index:
            raise RuntimeError("object name absent from rustc work product index")
        path.write_bytes(index.replace(name, b"..\\" + b"x" * (len(name) - 3), 1))

    reject(10, lambda s: next(s.parent.glob("*.lock")).unlink(), 0)
    reject(11, lambda s: next(s.parent.glob("*.lock")).write_bytes(b"x"), 0)
    reject(12, lambda s: (s.parent / "s-unknown-working").mkdir(), 0)
    reject(13, lambda s: (s / "dep-graph.bin").write_bytes(b"bad header"), 1)
    reject(14, lambda s: (s / "work-products.bin").write_bytes(b"bad header"), 1)
    reject(15, lambda s: next(s.glob("*.o")).unlink(), 1)
    reject(16, lambda s: next(s.glob("*.pre-lto.bc")).unlink(), 1)
    reject(17, bad_name, 1)
    reject(18, lambda s: os.link(s / "query-cache.bin", project / "alias"), 0)
    reject(24, lambda s: (s / "thin-lto-past-keys.bin").write_bytes(b"only-one-column\n"), 0)

    # Source redirection falls back to a cold compile. A private
    # destination redirect is unsafe even for ordinary rustc writes.
    wrong = "123456789abcdef0"
    with junction(unit / f"base-{wrong}", base):
        build(probe, tree(19), {2: 19}, 19, key=wrong, trace=(0, 0))
    with junction(tree(20), base):
        build(probe, tree(20), {}, 20, trace=None, error="unsafe or unavailable private Skyforge")
    build(probe, tree(21), {}, 21, key=KEY.upper(), trace=None, error="invalid baseline key")
    build(probe, tree(22), {}, 22, key="../bad", trace=None, error="invalid baseline key")
    conflict = subprocess.run([DRIVER, f"--skyforge-seed={KEY}", *args, f"-Cincremental={tree(26)}"],
                              cwd=probe, env=dict(env, SKYFORGE_SEMANTIC_DIR=str(project / "semantic")),
                              text=True, capture_output=True, timeout=30)
    if (not conflict.returncode or "conflicting baseline sources" not in conflict.stderr
            or tree(26).exists() or (project / "semantic").exists()):
        raise RuntimeError("competing checkpoint restoration reached the compiler")
    traversal = unit / ".." / unit.name / tree(25).name
    build(probe, traversal, {}, 25, trace=None, error="unsafe or unavailable private Skyforge")

    # A project-controlled response file must never set the driver's
    # raw, one-shot hint. It reaches rustc as an unrecognized option.
    (probe / "flags").write_text(f"--skyforge-seed={KEY}\n", encoding="ascii")
    injected = subprocess.run([DRIVER, "@flags", *args], cwd=probe, env=env, text=True,
                              capture_output=True, timeout=30)
    if (not injected.returncode or "skyforge-seed" not in injected.stderr
            or measurement(injected.stderr, *FIELDS) is not None):
        raise RuntimeError(f"unexpected handling of seed in response file\n{injected.stderr[-1000:]}")
    build(probe, tree(23), merged, 23)
    unchanged(base, original)
    print("Verified simultaneous direct seeds, physical sharing, private edits and immutable cold fallbacks")


if __name__ == "__main__":
    with tempfile.TemporaryDirectory(dir=ROOT / "target", prefix="seed-test-") as tmp:
        seed_test(Path(tmp))
