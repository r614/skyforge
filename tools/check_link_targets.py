"""Prove that two MSVC test executables keep independent journals in one host."""
import argparse
import json
import os
from pathlib import Path
import re
import tempfile
import time

from check_persistent import ROOT, environment, run
from check_persistent_link import decision
from compare import port
from profile_edit import limit_cpus


NAMES = ("east", "west")


def edit(tree, name, value):
    # Keep the same module names in both crates. A stale binary cannot
    # satisfy the external oracle after an edit or source reversion.
    # Cargo deduplicates identical LINK warnings. Change four modules
    # in east to get a distinct changed-module count in the two links.
    count = 32
    changed = 4 if name == "east" else 1
    code = "".join(f"mod m{i} {{ #[inline(never)] pub fn f()->u32 {{ "
                   f"std::hint::black_box({i + (value if i < changed else 0)}) }} }}\n"
                   for i in range(count))
    terms = "+".join(f"m{i}::f()" for i in range(count))
    code += f"""#[test] fn current() {{
        assert_eq!(env!("CARGO_CRATE_NAME"), "{name}");
        let expected = std::fs::read_to_string("expected-{name}").unwrap();
        assert_eq!(({terms}).to_string(), expected);
    }}
    """
    (tree / f"{name}.rs").write_text(code, encoding="ascii")
    (tree / f"expected-{name}").write_text(str(sum(range(count)) + changed * value), encoding="ascii")


def retire_workers(root, launcher, env):
    """Crowd the host pool so rustc exits while the original Cargo stays up."""
    settings = dict(env, SKYFORGE_RUSTC_WORKERS="0")
    for name in ("SKYFORGE_DEVELOPMENT", "SKYFORGE_RESUME_LINK", "SKYFORGE_COPIES"):
        settings.pop(name, None)
    for i in range(2):
        project = root / f"neighbour-{i}"
        project.mkdir()
        (project / "Cargo.toml").write_text(
            '[package]\nname="neighbour"\nversion="0.1.0"\nedition="2021"\n'
            '[workspace]\n[lib]\npath="lib.rs"\n')
        (project / "lib.rs").write_text("#[test] fn local() {}\n")
        run(["cargo", "generate-lockfile", "--offline"], project, settings)
        run([launcher, "test", "--release", "--lib", "--frozen", "--no-run"], project, settings)

    state = root / "local/.skyforge/sessions-v2"
    if len(list(state.glob("*/alive"))) != 3:
        raise RuntimeError("expected three live Cargo sessions, check available headroom")
    # Wait for both worker-only handoffs. A later request proves the same
    # Cargo graph survived and the two fresh workers consumed the seals.
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        if sum(p.stat().st_size > 8 for p in state.glob("links-*.sfl")) == len(NAMES):
            return
        time.sleep(.05)
    raise RuntimeError("failed to seal both links before Cargo shutdown")


def probe(root, args):
    tree = root / "project"
    spool = root / "spool"
    tree.mkdir()
    spool.mkdir()
    env = dict(environment(), CARGO_HOME=str(root / "home"), CARGO_INCREMENTAL="1",
               TEMP=str(spool), TMP=str(spool), LOCALAPPDATA=str(root / "local"),
               SKYFORGE_PORT=str(port()), SKYFORGE_DEVELOPMENT="slots", VSLANG="1033",
               SKYFORGE_SESSION_TRACE="1", SKYFORGE_TIME_PASSES="1", RUST_TEST_THREADS="1",
               SKYFORGE_RUSTC_WORKERS="2", SKYFORGE_BACKEND_JOBS="1", CARGO_BUILD_JOBS="1")
    if args.resume:
        env["SKYFORGE_RESUME_LINK"] = "1"
    if args.share:
        env["SKYFORGE_COPIES"] = str(tree)
    manifest = ('[package]\nname="sf_pair"\nversion="0.1.0"\nedition="2021"\n[workspace]\n'
                '[profile.release]\ncodegen-units=16\n')
    for name in NAMES:
        manifest += f'[[test]]\nname="{name}"\npath="{name}.rs"\n'
    (tree / "Cargo.toml").write_text(manifest, encoding="ascii")
    # A constant Cargo command is essential. Selecting a different --test
    # per invocation would create two hosts and never exercise alternation.
    command = [args.launcher.resolve(), *(["share"] if args.share else []),
               "test", "--release", "--frozen", "--test", "east", "--test", "west", "--no-run"]
    baseline = None
    cases = [("prime", (90, 140)), ("edit", (91, 141)), ("revert", (90, 140))]
    if args.retire:
        cases.extend([("retire", (95, 145)), ("after_retire", (96, 146))])
    if args.resume:
        cases.extend([("restart", (92, 142)), ("reset", (93, 143)), ("after_reset", (94, 144))])
    for kind, values in cases:
        if kind == "retire":
            retire_workers(root, args.launcher.resolve(), env)
        new_host = kind in ("restart", "reset")
        if new_host:
            if not args.shutdown:
                time.sleep(11)
            if args.shutdown or kind == "reset":
                action = "reset" if kind == "reset" else "shutdown"
                expected = "reset 2 saved link records" if action == "reset" else "skipped 0 busy"
                ms, _ = run([command[0], "session", action], tree, env, required_stdout=expected)
                assert not any((root / "local/.skyforge/sessions-v2").glob("*/alive"))
                print(json.dumps(dict(kind=action, before=kind, diagnostic_ms=ms)), flush=True)
            assert not list(spool.glob("skyforge-objects-*"))
            records = list((root / "local/.skyforge/sessions-v2").glob("links-*.sfl"))
            assert len(records) == len(NAMES)
            for record in records:
                assert record.read_bytes()[:8] == b"SFLINK05"
                assert (record.stat().st_size == 8) == (kind == "reset")
        for name, value in zip(NAMES, values):
            edit(tree, name, value)
        if kind == "prime":
            run(["cargo", "generate-lockfile", "--offline"], tree, env)
        elapsed, log = run(command, tree, env)
        warm = kind not in ("prime", "reset")
        if new_host and "resumed prepared session" in log:
            raise RuntimeError("host did not expire")
        rows = re.findall(r"journal_slot=(\d+) journal_warm=([01])(?: journal_crate=(\w+))?", log)
        slots = {int(slot): name for slot, _, name in rows}
        if (len(rows) != 2 or len(slots) != 2 or any(int(hit) != warm for _, hit, _ in rows)
                or (any(slots.values()) and set(slots.values()) != set(NAMES))
                or log.count("stage_reserved=1") != 2):
            raise RuntimeError(f"missing distinct journals on {kind}: {rows}\n{log[-1800:]}")
        if not warm:
            baseline = slots
        elif kind == "retire":
            if not all(s in log for s in (
                    "resumed prepared session", "graph_hit=1", "spawned=2 reused=0 fallback=0")):
                raise RuntimeError(f"expected two replacement workers on a live graph: {log[-1400:]}")
            baseline = slots
        elif new_host:
            # The order of the two target invocations can change when
            # Cargo starts again. Handoffs are keyed by target, not slot.
            baseline = slots
        elif slots != baseline or not all(s in log for s in (
                "resumed prepared session", "graph_hit=1", "reused=2")):
            raise RuntimeError(f"lost host or target identity on {kind}: {slots}\n{log[-1800:]}")
        # Only real LINK decisions count. An ILK or a matched receipt
        # alone doesn't establish that either link ran incrementally.
        verdict = decision(log)
        updates = log.lower().count("modules have changed since prior linking")
        if kind == "reset" and verdict != "full":
            raise RuntimeError("missing receipt failed to force a full link")
        if warm and (verdict != "incremental" or updates != 2):
            facts = [line[:300] for line in log.splitlines()
                     if re.search(r"(?i)lnk\d+|performing full|modules have|linker|journal_", line)]
            raise RuntimeError(f"expected two incremental links on {kind}: {facts}")
        for name in NAMES:
            exe, = (tree / "target").glob(f"**/skyforge-dev/**/{name}-*.exe")
            if not exe.with_suffix(".ilk").is_file():
                raise RuntimeError(f"missing LINK database for {exe}")
            run([exe], tree, env, required_stdout="test result: ok. 1 passed")
        print(json.dumps(dict(kind=kind, slots=slots, share=args.share, diagnostic_ms=elapsed,
                              decision=verdict, resume=args.resume, warm_receipts=sum(int(r[1]) for r in rows),
                              verified_images=2)), flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--launcher", type=Path, default=ROOT / "target/experiment/release/skyforge.exe")
    parser.add_argument("--share", action="store_true")
    parser.add_argument("--resume", action="store_true", help="also check idle expiry and a receipt reset")
    parser.add_argument("--shutdown", action="store_true", help="close idle sessions explicitly")
    parser.add_argument("--cpus", type=int, nargs="+")
    parser.add_argument("--retire", action="store_true", help="also check early compiler retirement")
    args = parser.parse_args()
    if args.retire and not args.resume:
        parser.error("--retire requires --resume")
    if os.name != "nt" or not args.launcher.with_name("skyforge-native-session-v1").is_file():
        parser.error("requires a prepared x64 MSVC --bitcode launcher")
    limit_cpus(args.cpus)
    with tempfile.TemporaryDirectory() as tmp:
        try:
            probe(Path(tmp), args)
            if args.shutdown:
                env = dict(environment(), LOCALAPPDATA=str(Path(tmp) / "local"))
                run([args.launcher.resolve(), "session", "shutdown"], Path(tmp), env,
                    required_stdout="closed 1 idle sessions, skipped 0")
            else:
                time.sleep(11)
        except Exception:
            time.sleep(11)  # let any remaining private host release its files
            raise
        if list((Path(tmp) / "spool").glob("skyforge-objects-*")) or list(
                (Path(tmp) / "spool").glob("skyforge-link-*.tmp")):
            raise RuntimeError("host left private link inputs behind")
