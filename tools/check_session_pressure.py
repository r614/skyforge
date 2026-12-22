"""Contract a disposable Linux scope while a prepared session is idle and busy."""
import argparse
import json
from pathlib import Path
import secrets
import subprocess
import sys
import tempfile
import time

from check_persistent import FOLDER, environment, run
from check_session_shutdown import SCRIPT, wait_until
from compare import port
from profile_edit import limit_cpus


def check(tree, launcher, unit):
    def limit(mib):
        # Only change the freshly created user scope running this script.
        membership, = (s[3:] for s in Path("/proc/self/cgroup").read_text().splitlines()
                       if s.startswith("0::"))
        if Path(membership).name != unit or not unit.startswith("skyforge-test-"):
            raise RuntimeError("not in the probe's own transient cgroup")
        subprocess.run(["systemctl", "--user", "set-property", "--runtime", unit, f"MemoryHigh={mib}M"],
                       check=True, timeout=10)
        high = Path("/sys/fs/cgroup", membership.lstrip("/"), "memory.high")
        assert int(high.read_text()) == mib * 2**20

    home = tree / "user"
    home.mkdir()
    state = home / ".skyforge/sessions-v2"
    settings = dict(environment(), SKYFORGE_PORT=str(port()), SKYFORGE_JOBS="1",
                    HOME=str(home), CARGO_HOME=str(tree / "cargo"), CARGO_INCREMENTAL="1")
    (tree / "Cargo.toml").write_text(
        '[package]\nname="idle_limit"\nversion="0.1.0"\nedition="2021"\n[workspace]\n'
        '[lib]\npath="lib.rs"\n')
    (tree / "build.rs").write_text(SCRIPT)
    (tree / "lib.rs").write_text("#[test] fn first() {}\n")
    phase = tree / "phase"
    run(["cargo", "generate-lockfile", "--offline"], tree, settings)
    cmd = [launcher, "test", "--lib", "--frozen", "--no-run"]

    def wait_for(live):
        deadline = time.monotonic() + 6
        while bool(list(state.glob("*/alive"))) != live:
            if time.monotonic() >= deadline:
                raise RuntimeError(f"expected host presence={live}")
            time.sleep(.03)

    def build(label):
        phase.write_text(label)
        return run(cmd, tree, settings)[1]

    build("first")
    wait_for(True)
    start = time.monotonic()
    limit(1024)
    wait_for(False)
    elapsed = round((time.monotonic() - start) * 1000)
    log = build("limited")
    assert "running once" in log and "limit=0" in log, log[-600:]
    wait_for(False)

    limit(2048)
    build("recovered")
    wait_for(True)
    phase.write_text("accepted")
    with subprocess.Popen(cmd, cwd=tree, env=settings, stdin=subprocess.DEVNULL,
                          stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True) as client:
        try:
            wait_until((tree / "started").exists, client)
            limit(1024)
        finally:
            (tree / "release").touch()
        _, log = client.communicate(timeout=30)
        assert client.returncode == 0 and "resumed prepared session" in log, log[-800:]
    wait_for(False)
    log = build("last")
    assert "running once" in log
    calls = (tree / "runs").read_text().splitlines()
    assert calls == ["first", "limited", "recovered", "accepted", "last"], calls
    print(json.dumps(dict(retire_ms=elapsed, once_under_pressure=True, restarted=True,
                          active_finished=True, script_phases=calls, remaining_hosts=0)))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--launcher", type=Path, default=FOLDER / "skyforge")
    parser.add_argument("--cpus", type=int, nargs="+", required=True)
    parser.add_argument("--scope", help=argparse.SUPPRESS)
    args = parser.parse_args()
    if sys.platform != "linux":
        parser.error("requires Linux with cgroup v2 and systemd user scopes")
    limit_cpus(args.cpus)
    if args.scope is None:
        scope = f"skyforge-test-{secrets.token_hex(12)}.scope"
        subprocess.run(["systemd-run", "--user", "--scope", "--quiet", "--unit", scope,
                        "-p", "MemoryHigh=2048M", "-p", "MemoryMax=3072M",
                        sys.executable, __file__, "--scope", scope, *sys.argv[1:]], check=True, timeout=120)
    else:
        with tempfile.TemporaryDirectory() as tmp:
            check(Path(tmp), args.launcher.resolve(strict=True), args.scope)
