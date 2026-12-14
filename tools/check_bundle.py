"""Exercise a packaged toolchain offline, without rustup, a prebuilt target or a registry."""
import argparse
import os
from pathlib import Path
import shutil
import socket
import time
import subprocess
import tempfile

from rustc import SUFFIX


def clean_env(root):
    env = {k: v for k, v in os.environ.items()
           if not k.startswith(("CARGO", "SKYFORGE", "RUST", "GIT_"))
           and k not in {"LD_LIBRARY_PATH", "DYLD_LIBRARY_PATH"}}
    env["PATH"] = os.pathsep.join(
        p for p in os.get_exec_path() if p and not any(
            (Path(p) / (tool + SUFFIX)).exists() for tool in ("cargo", "rustup", "rustc")))
    for tool in ("cargo", "rustup", "rustc"):
        if shutil.which(tool, path=env["PATH"]):
            raise RuntimeError(f"{tool} still visible")
    env.update(CARGO_HOME=str(root / "empty-cargo"), RUSTUP_HOME=str(root / "empty-rustup"),
               SKYFORGE_TRACE="1", SKYFORGE_CARGO_TRACE="1", SKYFORGE_IDLE_SECS="1",
               SKYFORGE_CARGO_CACHE=str(root / "cache"), CARGO_INCREMENTAL="1")
    return env


def check(installer, stock):
    with tempfile.TemporaryDirectory(prefix="Skyforge smoke ") as tmp:
        root = Path(tmp).resolve()
        env = clean_env(root)
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            env["SKYFORGE_PORT"] = str(sock.getsockname()[1])

        def run(*args, ok=True):
            p = subprocess.run(args, env=env, cwd=root, stdout=subprocess.PIPE,
                               stderr=subprocess.STDOUT, encoding="utf8", errors="replace")
            if (p.returncode == 0) != ok:
                raise RuntimeError(f"{args}: {p.returncode}\n{p.stdout}")
            return p.stdout

        install = (installer, "--root", root / "local tools")
        run(*install)
        run(*install)
        dest, = (root / "local tools").iterdir()
        moved = root / "moved runtime"
        dest.rename(moved)
        app = moved / "bin" / ("skyforge" + SUFFIX)
        plugin = moved / "bin" / ("cargo-skyforge" + SUFFIX)
        info = run(app, "version", "-v")
        if ("Skyforge" in info) == stock or "3d7cf6e93" not in info:
            raise RuntimeError(info)
        shell = subprocess.run([app, "enable"], input="cargo -V\ncargo skyforge --version\nexit\n", text=True,
                               cwd=root, env=env, capture_output=True, timeout=30)
        if shell.returncode or "3d7cf6e93" not in shell.stdout or "cargo-skyforge 0." not in shell.stdout:
            raise RuntimeError(shell.stdout + shell.stderr)
        if run(app, "cargo", "-V").strip() != info.splitlines()[0]:
            raise RuntimeError("unscheduled Cargo identity mismatch")
        (root / "Cargo.toml").write_text(
            '[package]\nname="probe"\nversion="0.1.0"\nedition="2021"\n[workspace]\n',
            encoding="ascii")
        (root / "src").mkdir()
        (root / "build.rs").write_text(
            'fn main(){ println!("cargo:rustc-env=VALUE=hello"); }', encoding="ascii")
        source = root / "src/lib.rs"
        test = ("test", "--release", "--offline")
        for i in range(3):
            source.write_text(
                '/// ```\n/// assert_eq!(probe::value(), ' + str(i) + ');\n/// ```\n'
                + f'pub fn value()->i32 {{ {i} }}\n'
                + f'#[test] fn edit_{i}() {{ assert_eq!(env!("VALUE"),"hello"); }}',
                encoding="ascii")
            output = run(app, *test) if i != 1 else run(plugin, "skyforge", *test)
            if (f"test edit_{i} ... ok" not in output or output.count("1 passed") < 2
                    or "skyforge: backend" not in output or "phase_slot=1" not in output):
                raise RuntimeError(output)
            if not stock and i == 2 and "phase=lock_hit" not in output:
                raise RuntimeError(output)
        source.write_text('compile_error!("expected failure");', encoding="ascii")
        if "expected failure" not in run(app, *test, ok=False):
            raise RuntimeError("failed compilation was not propagated")
        # System fallback must never attempt a second compilation after failure.
        env["CARGO"] = str(moved / "runtime/bin" / ("cargo" + SUFFIX))
        (root / "rust-toolchain.toml").write_text('[toolchain]\nchannel="stable"\n', encoding="ascii")
        if "using system Cargo" not in run(app, "version"):
            raise RuntimeError("project compiler selection ignored")
        # Windows cannot delete the running coordinator image.
        deadline = time.monotonic() + 12
        while "skyforge stopped" not in run(app, "status"):
            if time.monotonic() > deadline:
                raise RuntimeError("private coordinator did not shut down")
            time.sleep(0.2)
        print(info.splitlines()[0], "offline installation, relocation, builds, doctests, edits and fallback passed")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("installer", type=Path)
    parser.add_argument("--stock-cargo", action="store_true")
    args = parser.parse_args()
    check(args.installer.resolve(), args.stock_cargo)
