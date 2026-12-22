"""Exercise the pinned Linux partitioner with real LLVM objects and test binaries."""
from pathlib import Path
import socket
import subprocess
import tempfile

import benchmark
from build_experiment import DEST
from rustc import ROOT, STABLE, SUFFIX
from scaling import group_counters


def check(root):
    env = dict(benchmark.environment(STABLE), SKYFORGE_LLD_JOBS="1",
               SKYFORGE_SESSION_TRACE="1")
    compiler = DEST / "skyforge-rustc"
    source = root / "fixture.rs"
    cache = root / "incremental"
    exe = root / "fixture"
    modules = "".join(
        f"mod m{i} {{ #[inline(never)] pub fn f(x:u32)->u32 {{ x + {i} }} }}\n"
        for i in range(32))
    calls = " + ".join(f"m{i}::f(x)" for i in range(32))
    for i in range(7):
        extra = i % 2 == 1
        helper = "mod added { #[inline(never)] pub fn f(x:u32)->u32 { x * 7 } }" if extra else ""
        term = " + added::f(x)" if extra else ""
        answer = 32 * i + sum(range(32)) + (7 * i if extra else 0)
        source.write_text(modules + helper + f"""
            #[test] fn value() {{
                let x = std::hint::black_box({i}u32);
                assert_eq!({calls}{term}, {answer});
            }}
        """, encoding="utf-8")
        if i in (3, 5):
            hint, = cache.glob("*/s-*/skyforge-groups-v2.bin")
            if i == 3:
                hint.unlink()
                hint.write_bytes(b"truncated")
            else:
                # Even a valid layout must not be read through a symlink.
                target = hint.rename(root / "old-layout")
                hint.symlink_to(target)
        output = benchmark.output(env, compiler, "--test", source, "--print=link-args", "-O", "-Ccodegen-units=8",
                                  f"-Cincremental={cache}", "-o", exe)
        if "--threads=1" not in output or "-fuse-ld=lld" not in output:
            raise RuntimeError(f"expected a capped ELF LLD link: {output}")
        result = group_counters(output)
        if not result or result["plan_reused"] != int(i not in (0, 3, 5)):
            raise RuntimeError(f"unexpected partition on edit {i}: {output}")
        if i in (1, 2, 4, 6) and not result["added_inputs" if extra else "removed_inputs"]:
            raise RuntimeError(f"expected a module change on edit {i}: {result}")
        subprocess.run([exe], env=env, check=True)


def check_selection(root):
    # Let Cargo resolve both the project's default compiler and an override.
    # The override forwards to the same compiler but must never be bypassed.
    env = dict(benchmark.environment(STABLE), SKYFORGE_TRACE="1", SKYFORGE_IDLE_SECS="1")
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        env["SKYFORGE_PORT"] = str(sock.getsockname()[1])
    (root / "Cargo.toml").write_text(
        '[package]\nname="routing"\nversion="0.1.0"\nedition="2021"\n'
        '[lib]\npath="fixture.rs"\n[profile.test]\ncodegen-units=8\n')
    (root / ".cargo").mkdir()
    config = root / ".cargo/config.toml"
    shim = root / "override"
    shim.write_text('#!/bin/sh\necho called >> shim.log\nexec rustc "$@"\n')
    shim.chmod(0o700)
    launcher = ROOT / "target/partition/release/skyforge.exe" if SUFFIX else DEST / "skyforge"
    modes = ["auto", "off", "nonincremental"]
    if not SUFFIX:
        modes.append("override")
    for mode in modes:
        # Cargo 1.100.1 defaults to non-incremental builds under CI=true.
        # Exercise both paths independently of the runner's environment.
        settings = dict(env, CARGO_INCREMENTAL="0" if mode == "nonincremental" else "1")
        if mode == "off":
            settings["SKYFORGE_CGU_GROUPS"] = "off"
        if mode == "override":
            config.write_text('[build]\nrustc="./override"\n')
        result = subprocess.run([launcher, "test", "--offline", "--lib",
                                 "--target-dir", f"out-{mode}"], cwd=root, env=settings,
                                stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
        selected = "using prepared partition driver" in result.stdout
        if result.returncode or selected != (mode == "auto") or "1 passed" not in result.stdout:
            raise RuntimeError(f"unexpected selection in {mode}: {result.stdout}")
        if mode == "override" and not (root / "shim.log").is_file():
            raise RuntimeError("Cargo compiler override was skipped")


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as work:
        if SUFFIX:
            (Path(work) / "fixture.rs").write_text("#[test] fn smoke() {}")
        else:
            check(Path(work))
        check_selection(Path(work))
