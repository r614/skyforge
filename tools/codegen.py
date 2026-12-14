"""Check native reuse by file identity and execute each edited program."""
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
from time import perf_counter_ns


def run(driver, mode):
    env = {k: v for k, v in os.environ.items() if not k.startswith("SKYFORGE_")}
    if mode != "rustc":
        env.update(SKYFORGE_FUNCTIONS="1", SKYFORGE_TRACE="1")
    if mode == "combined":
        env["SKYFORGE_MSVC_INCREMENTAL"] = "1"
    with tempfile.TemporaryDirectory(prefix="sf-functions-") as tmp:
        root = Path(tmp)
        updates = 0
        previous = {}
        for step, (a, b) in enumerate([(10, 11), (12, 11), (13, 11), (13, 14), (13, 15), (16, 15)]):
            values = [a, b, *range(20, 420)]
            functions = [
                f"#[inline(never)] fn f{i}(x:u32)->u32 {{ x.wrapping_add({v}).rotate_left(3) }}"
                for i, v in enumerate(values)]
            calls = ",".join(f"f{i}(x)" for i in range(len(values)))
            source = "\n".join(functions) + (
                'fn main(){let x=std::hint::black_box(1);println!("{}",[' + calls +
                '].iter().sum::<u32>());}')
            (root / "probe.rs").write_text(source, encoding="ascii")
            start = perf_counter_ns()
            p = subprocess.run([driver, "probe.rs", "--crate-type=bin", "-O", "-Cincremental=inc",
                                *(["-Wlinker_info"] if mode == "combined" else [])],
                               cwd=root, env=env, capture_output=True, encoding="utf-8", errors="replace")
            wall = (perf_counter_ns() - start) // 1000
            if p.returncode:
                raise RuntimeError(p.stderr)
            exe = root / ("probe.exe" if os.name == "nt" else "probe")
            if int(subprocess.check_output([exe], cwd=root)) != 8 * (sum(values) + len(values)):
                raise RuntimeError(f"stale result at {mode} step {step}")
            # Hold the old inode through rustc GC to rule out file ID recycling.
            objects = {path.name: path for path in root.glob("inc/*/s-*/*.o")}
            reused = [name for name in objects.keys() & previous.keys()
                      if objects[name].samefile(previous[name])]
            isolated = [name for name in objects if name.startswith("sf1") and len(name) == 37]
            metrics = {k: int(v) for k, v in re.findall(r"(\w+)=(\d+)", p.stderr)}
            if mode == "combined":
                if not metrics.get("stable_objects") or "LNK4075" in p.stderr:
                    raise RuntimeError(p.stderr)
                metrics["full_link"] = "performing full link" in p.stderr
                metrics["link_update"] = (not metrics["full_link"] and
                                          "modules have changed since prior linking" in p.stderr)
                updates += int(metrics["link_update"])
            print(json.dumps(dict(mode=mode, step=step, wall_us=wall, objects=len(objects),
                                  reused=len(reused), reused_functions=len(set(isolated) & set(reused)),
                                  **metrics)), flush=True)
            if mode != "rustc":
                if step and not isolated:
                    raise RuntimeError(p.stderr)
                if step >= 3 and not set(isolated).intersection(reused):
                    raise RuntimeError("unchanged function was not reused\n" + p.stderr)
            snapshot = root / str(step)
            snapshot.mkdir()
            previous = {name: snapshot / name for name in objects}
            for name, path in objects.items():
                os.link(path, previous[name])
        if mode == "combined" and not updates:
            print("No English incremental LINK confirmation. Check the native linker diagnostics.",
                  file=sys.stderr)


def invalidation(driver):
    # A moved caller needs an internal callee in its original unit. Change
    # the callee's ABI, fail a compile, then remove the split altogether.
    env = {k: v for k, v in os.environ.items() if not k.startswith("SKYFORGE_")}
    env.update(SKYFORGE_FUNCTIONS="1", SKYFORGE_TRACE="1")
    if sys.platform == "win32":
        env["SKYFORGE_MSVC_INCREMENTAL"] = "1"
    with tempfile.TemporaryDirectory(prefix="sf-call-") as tmp:
        root = Path(tmp)
        exe = root / ("call.exe" if os.name == "nt" else "call")
        for i, ty in enumerate(["u32", "u32", "u64", "bad", "u64", "u32", "u32"]):
            if i == 5:
                env.pop("SKYFORGE_FUNCTIONS")
                for database in root.glob("*.ilk"):
                    database.unlink()
            (root / "call.rs").write_text(
                f"#[inline(never)] fn helper(x:{ty})->{ty} {{ x + 7 }}\n"
                f"#[inline(never)] fn caller(x:u32)->u32 {{ helper(x as {ty}) as u32 + {i} }}\n"
                + "".join(f"#[inline(never)] fn f{j}(x:u32)->u32 {{ x + {j} }}\n" for j in range(8))
                + 'fn main(){let x=std::hint::black_box(9);println!("{}",caller(x)'
                + "".join(f"+f{j}(x)" for j in range(8)) + ");}", encoding="ascii")
            p = subprocess.run([driver, "call.rs", "--crate-type=bin", "-O", "-Cincremental=inc"],
                               cwd=root, env=env, capture_output=True, encoding="utf-8", errors="replace")
            if ty == "bad":
                if not p.returncode or "E0425" not in p.stderr:
                    raise RuntimeError(p.stderr)
                continue
            if p.returncode or (i == 1 and "functions isolated=1" not in p.stderr):
                raise RuntimeError(p.stderr)
            if int(subprocess.check_output([exe], cwd=root)) != 116 + i:
                raise RuntimeError(f"stale caller at step {i}")
        # Caller-specified link arguments win, and one CGU leaves no budget.
        env["SKYFORGE_FUNCTIONS"] = "1"
        cmd = [driver, "call.rs", "--crate-type=bin", "-O", "-Cincremental=single",
               "-Ccodegen-units=1"]
        if sys.platform == "win32":
            cmd.append("-Clink-arg=/NOLOGO")
        for _ in range(2):
            p = subprocess.run(cmd, cwd=root, env=env, capture_output=True, encoding="utf-8",
                               errors="replace")
            if p.returncode or "stable_objects=" in p.stderr or "functions isolated=" in p.stderr:
                raise RuntimeError(p.stderr)
            if int(subprocess.check_output([exe], cwd=root)) != 122:
                raise RuntimeError("stale single-unit result")
        print(json.dumps({"invalidation": "ok"}))


def test_link_policy(driver):
    with tempfile.TemporaryDirectory(prefix="sf-test-link-") as tmp:
        root = Path(tmp)
        env = {k: v for k, v in os.environ.items() if not k.startswith("SKYFORGE_")}
        for step, mode in enumerate(["1", "force", "force", "1"]):
            env.update(SKYFORGE_MSVC_INCREMENTAL=mode, SKYFORGE_TRACE="1")
            (root / "probe.rs").write_text(
                f'#[test] fn edit_{step}() {{ assert_eq!(std::hint::black_box({step}), {step}); }}',
                encoding="ascii")
            p = subprocess.run([driver, "--test", "probe.rs", "-O", "-Cincremental=inc"],
                               cwd=root, env=env, capture_output=True, encoding="utf8", errors="replace")
            compact = "compact_test=1" in p.stderr
            linked = "stable_objects=" in p.stderr
            if p.returncode or compact != (mode == "1") or linked != (mode == "force"):
                raise RuntimeError(p.stderr)
            out = subprocess.check_output([root / "probe.exe"], cwd=root, text=True)
            if f"test edit_{step} ... ok" not in out or "1 passed" not in out:
                raise RuntimeError(out)
        print(json.dumps({"test_link_policy": "ok"}))


if __name__ == "__main__":
    run(os.environ["RUSTC"], "rustc")
    run(sys.argv[1], "functions")
    if sys.platform == "win32":
        run(sys.argv[1], "combined")
        test_link_policy(sys.argv[1])
    invalidation(sys.argv[1])
