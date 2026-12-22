"""Check graceful shutdown and abrupt exits in a private profile with one Cargo job."""
import argparse
import json
import os
from pathlib import Path
import secrets
import signal
import subprocess
import tempfile
import time

from check_persistent import FOLDER, SUFFIX, environment, run
from compare import port
from profile_edit import limit_cpus


SCRIPT = """
use std::{fs, io::Write, path::Path, thread::sleep, time::Duration};
fn main() {
    // The missing input deliberately forces execution on every command.
    println!("cargo:rerun-if-changed=always-missing");
    let phase = fs::read_to_string("phase").unwrap();
    let mut file = fs::OpenOptions::new().create(true).append(true).open("runs").unwrap();
    writeln!(file, "{phase}").unwrap();
    if phase == "accepted" || phase == "busy" {
        fs::write("started", "").unwrap();
        for _ in 0..1000 {
            if Path::new("release").exists() { return; }
            sleep(Duration::from_millis(10));
        }
        panic!("test client timed out");
    }
    if phase == "finish" { panic!("intentional stop"); }
}
"""


def wait_until(ready, process):
    deadline = time.monotonic() + 20
    while not ready():
        if process.poll() is not None or time.monotonic() >= deadline:
            raise RuntimeError(f"missing session transition, exit code {process.returncode}")
        time.sleep(.01)


def probe(tree, launcher, case):
    tree.mkdir()
    home = tree / "profile"
    home.mkdir()
    state = home / ".skyforge/sessions-v2"
    env = dict(environment(), SKYFORGE_SESSION_TRACE="1", SKYFORGE_PORT=str(port()),
               SKYFORGE_BACKEND_JOBS="1", SKYFORGE_RUSTC_WORKERS="0", CARGO_INCREMENTAL="1",
               HOME=str(home), LOCALAPPDATA=str(home), CARGO_HOME=str(tree / "cargo"))
    (tree / "Cargo.toml").write_text(
        '[package]\nname="sf_exit"\nversion="0.1.0"\nedition="2021"\n[workspace]\n'
        '[lib]\npath="lib.rs"\n', encoding="ascii")
    (tree / "build.rs").write_text(SCRIPT, encoding="ascii")
    src = tree / "lib.rs"
    src.write_text("#[test] fn first() {}\n", encoding="ascii")
    phase = tree / "phase"
    phase.write_text("prime", encoding="ascii")
    run(["cargo", "generate-lockfile", "--offline"], tree, env)
    args = ["test", "--lib", "--no-run", "--frozen"]
    nonce = secrets.token_hex(8)
    command = [launcher, *args]
    options = dict(cwd=tree, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL)
    # Start our own host directly so the test has a process handle. Never
    # search for or terminate any other session on the machine.
    with subprocess.Popen([launcher, "--skyforge-host", nonce, *args], **options) as host:
        closer = None
        try:
            wait_until(lambda: any(state.glob(f"*-{nonce}/result")), host)
            old, = state.glob(f"*-{nonce}")
            assert (old / "result").read_text() == "0", (old / "err").read_text()[-900:]
            (old / "result").unlink()
            wait_until((old / "idle").exists, host)
            phase.write_text(case, encoding="ascii")
            src.write_text('#[test] fn current() { assert_eq!(std::fs::read_to_string("phase").unwrap(), '
                           f'"{case}"); }}\n', encoding="ascii")
            if case == "idle" or (case == "unclaimed" and os.name == "nt"):
                host.kill()
                host.wait(timeout=5)
                assert (old / "idle").exists()
                if case == "unclaimed":
                    # No portable SIGSTOP on Windows. Hold a fresh test
                    # marker in this now dispatcher-free directory and drop
                    # it just after the client claims the actual idle ticket.
                    (old / "alive").touch(exist_ok=False)
            elif case in ("unclaimed", "racing"):
                host.send_signal(signal.SIGSTOP)
                # Wait for the signal, not just delivery to the kernel.
                _, status = os.waitpid(host.pid, os.WUNTRACED)
                assert os.WIFSTOPPED(status)
                if case == "racing":
                    # The host cannot yet withdraw its idle ticket. Let a
                    # real client claim it after a real shutdown signal.
                    closer = subprocess.Popen([launcher, "session", "shutdown"], **options)
                    wait_until((old / "shutdown").exists, closer)
            start = time.monotonic()
            with subprocess.Popen(command, **options, stderr=subprocess.PIPE, text=True) as client:
                try:
                    if case != "idle":
                        event = old / "request" if case in ("unclaimed", "racing") else tree / "started"
                        wait_until(event.exists, client)
                        if case == "racing":
                            host.send_signal(signal.SIGCONT)
                        elif case == "busy":
                            run([launcher, "session", "shutdown"], tree, env,
                                required_stdout="closed 0 idle sessions, skipped 1")
                            book = state / "links-00.sfl"
                            saved = b"SFLINK05" + bytes(56 + 65 + 32)
                            book.write_bytes(saved)
                            _, error = run([launcher, "session", "reset"], tree, env, success=False)
                            assert "cannot reset while a session is busy" in error, error
                            assert book.read_bytes() == saved
                            assert not (old / "shutdown").exists()
                            (tree / "release").touch()
                        elif case == "unclaimed" and os.name == "nt":
                            (old / "alive").unlink()
                        else:
                            host.kill()
                            host.wait(timeout=5)
                        if case == "accepted":
                            (tree / "release").touch()
                    _, log = client.communicate(timeout=20)
                finally:
                    if client.poll() is None:
                        client.kill()
            elapsed = round(1000 * (time.monotonic() - start))
            if case in ("busy", "racing"):
                assert client.returncode == 0 and "cycle=2" in log, log[-700:]
                if closer is None:
                    run([launcher, "session", "shutdown"], tree, env,
                        required_stdout="closed 1 idle sessions, skipped 0")
                else:
                    assert closer.wait(timeout=5) == 0
                assert host.wait(timeout=5) == 0 and not old.exists()
        finally:
            (tree / "release").touch()
            if host.poll() is None:
                host.kill()
            if closer is not None and closer.poll() is None:
                closer.kill()
                closer.wait(timeout=5)
    assert ("resumed prepared session" in log) == (case != "idle"), log[-700:]
    calls = (tree / "runs").read_text().splitlines()
    assert calls == ["prime", case], calls
    if case == "accepted":
        assert client.returncode != 0 and "lost session host" in log, log[-700:]
    else:
        assert client.returncode == 0, log[-700:]
        if case not in ("busy", "racing"):
            assert "cycle=1" in log, log[-700:]
            assert any(p.parent != old for p in state.glob(f"{old.name[:16]}-*/alive")), "session key changed"
        assert not (old / "request").exists()
        exe, = [p for p in (tree / "target").rglob("sf_exit-*" + SUFFIX)
                if p.is_file() and p.parent.name in ("deps", "out") and os.access(p, os.X_OK)]
        run([exe], tree, env, required_stdout="test result: ok. 1 passed")
    # The next explicit invocation must still be able to execute. End
    # this private session with a deliberate build error before cleanup.
    phase.write_text("finish", encoding="ascii")
    _, last = run(command, tree, env, success=False)
    assert "intentional stop" in last and (tree / "runs").read_text().splitlines() == calls + ["finish"]
    result = dict(case=case, client_ms=elapsed, exit_code=client.returncode,
                  script_executions=calls.count(case), next_command_checked=True)
    if case == "busy":
        result["reset_refused"] = True
    print(json.dumps(result), flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--launcher", type=Path, default=FOLDER / ("skyforge" + SUFFIX))
    parser.add_argument("--cpus", type=int, nargs="+")
    args = parser.parse_args()
    limit_cpus(args.cpus)
    with tempfile.TemporaryDirectory() as tmp:
        try:
            cases = ["busy", "idle", "unclaimed", "accepted"]
            if os.name != "nt":
                cases.append("racing")
            for case in cases:
                probe(Path(tmp) / case, args.launcher.resolve(strict=True), case)
        except Exception:
            time.sleep(11)  # allow a surviving private host to exit before cleanup
            raise
