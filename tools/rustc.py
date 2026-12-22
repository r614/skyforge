"""Build the isolated rustc driver, verify its toolchain and run a Skyforge command."""
import os
from pathlib import Path
import subprocess
import sys

ROOT = Path(__file__).resolve().parents[1]
PIN = "nightly-2026-09-28"
STABLE = "1.100.1"
SUFFIX = ".exe" if os.name == "nt" else ""


def main(args):
    stable = args[:1] == ["--stable"]
    pin = STABLE if stable else PIN
    if stable:
        args = args[1:]
    if not args:
        sys.exit("usage: python tools/rustc.py [--stable] build-driver | setup | session-setup | session-bench PROJECT... | native test | share test --release | cargo test | benchmark | oss PROJECT... | checkpoint | codegen | worker | startup")
    env = os.environ.copy()
    env.pop("RUSTC_BOOTSTRAP", None)
    env["RUSTUP_TOOLCHAIN"] = pin
    compiler = Path(subprocess.check_output(
        ["rustup", "which", "--toolchain", pin, "rustc"], text=True).strip())
    sysroot = compiler.parent.parent
    if args[0] in ("benchmark", "oss", "session-bench", "startup"):
        from benchmark import select_installed_toolchain
        select_installed_toolchain(env, compiler)
    lib_path = {"win32": "PATH", "darwin": "DYLD_LIBRARY_PATH"}.get(sys.platform, "LD_LIBRARY_PATH")
    for key, path in [(lib_path, sysroot / "lib"), ("PATH", compiler.parent)]:
        env[key] = os.pathsep.join(filter(None, [str(path), env.get(key)]))
    cargo = compiler.with_name("cargo" + SUFFIX)
    env.update(CARGO=str(cargo), RUSTC=str(compiler))
    build = dict(env, RUSTC_WRAPPER="", RUSTC_WORKSPACE_WRAPPER="")
    binaries = []
    for folder, name in [(ROOT, "cargo-skyforge"), (ROOT / "driver", "skyforge-rustc")]:
        target = ROOT / "target" / ("stable" if stable else "pinned")
        if stable and name == "skyforge-rustc":
            # rustc_private is confined to this one developer-built executable.
            build["RUSTC_BOOTSTRAP"] = "skyforge_rustc"
        if name == "skyforge-rustc" and sys.platform == "linux":
            build["LIBRARY_PATH"] = os.pathsep.join(filter(None, [str(sysroot / "lib"), env.get("LIBRARY_PATH")]))
        subprocess.run([cargo, "build", "--locked", "--release", "--target-dir", target],
                       env=build, cwd=folder, check=True)
        binaries.append(target / "release" / (name + SUFFIX))
    wrapper, driver = binaries
    for flag in [["-vV"], ["--print", "sysroot"]]:
        if (subprocess.check_output([compiler, *flag], env=env) !=
                subprocess.check_output([driver, *flag], env=env)):
            sys.exit("skyforge-rustc and the pinned rustc disagree on " + " ".join(flag))
    if args == ["build-driver"]:
        print(driver)
        return 0
    if args[0] in ("session-setup", "session-bench"):
        if not stable:
            sys.exit("session commands require --stable")
        subprocess.run([sys.executable, ROOT / "tools/build_cargo.py", "--stable",
                        "--jobs", os.environ.get("CARGO_BUILD_JOBS", "1")],
                       stdout=sys.stderr, check=True)
        if sys.platform == "win32" and b"host: x86_64-pc-windows-msvc" in subprocess.check_output(
                [compiler, "-vV"], env=env):
            from link_runtime import prepare
            prepare(driver, pin)
            if args[0] == "session-setup":
                subprocess.run([sys.executable, ROOT / "tools/build_experiment.py", "--partition"],
                               stdout=sys.stderr, check=True)
                print(ROOT / "target/partition/release/skyforge.exe")
                return 0
        if args[0] == "session-setup":
            if sys.platform == "linux" and b"host: x86_64-unknown-linux-gnu" in subprocess.check_output(
                    [compiler, "-vV"], env=env):
                subprocess.run([sys.executable, ROOT / "tools/build_experiment.py"],
                               stdout=sys.stderr, check=True)
                print(ROOT / "target/experiment/release/skyforge")
                return 0
            print(wrapper.with_name("skyforge" + SUFFIX))
            return 0
        return subprocess.call([sys.executable, ROOT / "tools/session_bench.py", *args[1:]], env=env)
    if args == ["setup"]:
        # Treat these as installed binaries. The shell launchers never run
        # build commands, rustup or compiler probes behind the user's back.
        marker = target / "sysroot"
        stage = marker.with_suffix(f".{os.getpid()}.tmp")
        stage.write_bytes(os.fsencode(sysroot))
        stage.replace(marker)
        print(ROOT / "tools" / ("skyforge.ps1" if os.name == "nt" else "skyforge.sh"))
        return 0
    if args[0] == "oss":
        env["CARGO_HOME"] = str(ROOT / "target" / "benchmark-cargo")
        cmd = [sys.executable, ROOT / "tools/parallel.py", "--driver", driver, *args[1:]]
    elif args[0] == "startup":
        env["CARGO_HOME"] = str(ROOT / "target" / "benchmark-cargo")
        cmd = [sys.executable, ROOT / "tools/test_startup.py", driver, *args[1:]]
    elif args[0] in ("checkpoint", "codegen"):
        if args[0] == "codegen" and sys.platform == "win32":
            subprocess.run([cargo, "test", "--locked", "--release", "--target-dir", target],
                           env=build, cwd=ROOT / "driver", stdout=sys.stderr, check=True)
        cmd = [sys.executable, ROOT / "tools" / (args[0] + ".py"), driver]
    elif args[0] == "worker":
        cmd = [sys.executable, ROOT / "tools/rustc_worker.py", driver, *args[1:]]
    elif args[0] == "benchmark":
        cmd = [sys.executable, ROOT / "tools/warm.py", wrapper, wrapper, "--driver", driver, *args[1:]]
    else:
        env.update(RUSTC=str(driver), SKYFORGE_PHASE_LINK="1")
        if args[0] != "native" and "SKYFORGE_SEMANTIC_DIR" not in env:
            try:
                git = subprocess.check_output(
                    ["git", "rev-parse", "--path-format=absolute", "--git-common-dir"],
                    text=True, stderr=subprocess.DEVNULL).strip()
                state = Path(git) / "skyforge"
            except (OSError, subprocess.CalledProcessError):
                state = Path.cwd() / "target" / "skyforge"
            env["SKYFORGE_SEMANTIC_DIR"] = str(state / "semantic")
        if args[0] == "native":
            env["SKYFORGE_NATIVE_SCHEDULE"] = "1"
            cmd = [cargo, *args[1:]]
        elif args[0] == "cargo":
            cmd = [cargo, *args[1:]]
        else:
            cmd = [wrapper, "skyforge", *args]
    return subprocess.call(cmd, env=env)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
