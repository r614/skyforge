"""Race two offline Cargo sessions with overlapping registry validations."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
import os
from pathlib import Path
import re
import socket
import subprocess
import sys
import tempfile
import threading

from check_graph import sparse_fixture, replace, write
from check_session import session
from rustc import STABLE


def check(launcher, root):
    cargo = Path(subprocess.check_output(
        ["rustup", "which", "--toolchain", STABLE, "cargo"], text=True).strip())
    home = root / "home"
    index, manifest = sparse_fixture(home)
    env = {k: v for k, v in os.environ.items()
           if not k.startswith(("SKYFORGE_", "RUSTC", "CARGO", "RUST_TEST_", "GIT_"))
           and k not in {"RUSTFLAGS", "MAKEFLAGS", "MFLAGS"}}
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        env["SKYFORGE_PORT"] = str(s.getsockname()[1])
    env.update(CARGO_HOME=str(home), PATH=str(cargo.parent) + os.pathsep + env["PATH"],
               CARGO_TERM_COLOR="never", RUSTUP_TOOLCHAIN=STABLE, SKYFORGE_SESSION_IDLE="60",
               SKYFORGE_IDLE_SECS="2", SKYFORGE_BATCH_VALIDATION="1",
               SKYFORGE_TRACE="1", SKYFORGE_SESSION_TRACE="1")
    requests, keys = [], []
    with ExitStack() as scope:
        for i in range(2):
            tree = root / f"app-{i}"
            write(tree / "Cargo.toml", '[package]\nname="app"\nversion="0.1.0"\nedition="2021"\n'
                  '[workspace]\n[dependencies]\nsfgraph="=1.0.0"\n# a\n')
            write(tree / "src/lib.rs", '#[test] fn current(){assert_eq!(sfgraph::VALUE,"reg");}')
            subprocess.run([cargo, "generate-lockfile", "--offline"], env=env, cwd=tree, check=True)
            request, _ = scope.enter_context(session(launcher, env, tree, "--lib"))
            text = request("graph_hit=0", "1 passed")
            keys.append(re.search(r"registry check_id=([a-f0-9]{64})", text)[1])
            requests.append(request)
        if keys[0] != keys[1]:
            raise RuntimeError("private source paths entered the registry group")
        gate = home / "skyforge" / ("check-" + keys[0])
        pool = scope.enter_context(ThreadPoolExecutor(max_workers=2))

        def pair(expected):
            barrier = threading.Barrier(2, timeout=10)

            def invoke(i):
                barrier.wait()
                return requests[i](f"graph_hit={expected[i]}", "1 passed")

            return "".join(pool.map(invoke, range(2)))

        # Prove a real join, with bounded retries for an unlucky scheduling gap.
        for _ in range(8):
            result = pair([1, 1])
            if "validated_peer=1" in result and "validator=1" in result:
                break
        else:
            raise RuntimeError(f"no overlapping validation observed\n{result}")
        if gate.exists():
            raise RuntimeError("left a persistent validation result")
        replace(root / "app-0/Cargo.toml", b"# a", b"# b")
        pair([0, 1])

        # An old receipt, even with the exact previous digest, cannot make a
        # same-size, same-timestamp edit to a shared index record acceptable.
        gate.write_bytes(bytes.fromhex(keys[0]))
        replace(index, b'etag: "a"', b'etag: "b"')
        text = requests[0]("graph_hit=0", "1 passed")
        if "registry check_id=" + keys[0] in text:
            raise RuntimeError("different registry bytes shared an identity")
        gate.unlink()
        pair([1, 0])
        # An interrupted admission and no completed check must also fall back.
        new_key = re.search(r"registry check_id=([a-f0-9]{64})", text)[1]
        abandoned = gate.with_name("check-" + new_key)
        abandoned.touch(exist_ok=False)
        replace(manifest, b"# a", b"# b")
        requests[0]("graph_hit=0", "1 passed")
        if abandoned.exists():
            raise RuntimeError("abandoned empty gate was not reclaimed")
        pair([1, 0])
        # The leader finds a change. It must leave any waiting peers with
        # no receipt. A later caller must observe a new change independently.
        replace(index, b'etag: "b"', b'etag: "c"')
        pair([0, 0])
        replace(index, b'etag: "c"', b'etag: "d"')
        requests[0]("graph_hit=0", "1 passed")
        pair([1, 0])
    print("Concurrent validation, independent manifests, stale receipts and interrupted checks passed.")


if __name__ == "__main__":
    with tempfile.TemporaryDirectory(prefix="sf-batch-") as tmp:
        check(Path(sys.argv[1]).resolve(), Path(tmp).resolve())
