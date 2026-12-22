"""One small MSVC test target. Prove LINK decisions or time two isolated Jobs."""
import argparse
from contextlib import contextmanager, ExitStack
import json
import multiprocessing
import os
from pathlib import Path
import re
import shutil
from statistics import median
import sys
import tempfile
import time

from check_persistent import ROOT, environment, run
from compare import port
from profile_edit import limit_cpus


def edit(tree, value):
    # A separate oracle also catches a stale image after a source reversion.
    code = "".join(f"mod m{i} {{ #[inline(never)] pub fn f()->u32 {{ "
                   f"std::hint::black_box({i or value}) }} }}\n" for i in range(32))
    calls = "+".join(f"m{i}::f()" for i in range(32))
    code += f"""#[test] fn current() {{
        let expected = std::fs::read_to_string("expected").unwrap();
        assert_eq!(({calls}).to_string(), expected);
        assert_eq!(std::env::current_dir().unwrap(), std::path::Path::new(env!("CARGO_MANIFEST_DIR")));
    }}
    """
    (tree / "lib.rs").write_text(code, encoding="ascii")
    (tree / "expected").write_text(str(value + sum(range(32))), encoding="ascii")


def rewrite_stub(path):
    old = path.stat()
    # Modify one harmless byte of the disposable DOS stub,
    # preserving identity, length and last-write time.
    with path.open("r+b") as image:
        pos = image.read(256).index(b"This program")
        image.seek(pos)
        image.write(b"t")
    os.utime(path, ns=(old.st_atime_ns, old.st_mtime_ns))
    new = path.stat()
    assert (old.st_ino, old.st_size, old.st_mtime_ns) == (new.st_ino, new.st_size, new.st_mtime_ns)


def decision(log):
    # One link per build. LINK can announce changes and then reject the ILK.
    msg = log.lower()
    if "lnk4075" in msg or "lnk4076" in msg:
        return "ignored"
    if "performing full link" in msg or "lnk6004" in msg:
        return "full"
    if re.search(r"\blnk\d{4}\b", msg):
        return "unknown"
    if "modules have changed since prior linking" in msg:
        return "incremental"
    return "unknown"


def check_fresh_compilers(root, template, command, env, share, resume):
    # A single Cargo host owns the live receipt, but no rustc process
    # survives long enough to retain the previous stamp in memory.
    tree = root / "workerless"
    tree.mkdir()
    for name in ("Cargo.toml", "Cargo.lock"):
        shutil.copyfile(template / name, tree / name)
    settings = dict(env, SKYFORGE_RUSTC_WORKERS="0", SKYFORGE_PORT=str(port()),
                    SKYFORGE_DEVELOPMENT="slots", SKYFORGE_RESUME_LINK=str(int(resume)))
    if share:
        settings["SKYFORGE_COPIES"] = str(tree)
    for i, kind in enumerate(("fresh_prime", "fresh_edit", "fresh_bytes")):
        if i == 2:
            rewrite_stub(binary)
        edit(tree, 130 + i)
        ms, log = run(command, tree, settings)
        assert "spawned=0 reused=0 fallback=1" in log, log[-1200:]
        assert ("resumed prepared session" in log) == bool(i), log[:700]
        warm, = re.findall(r"journal_warm=([01])", log)
        verdict = decision(log)
        assert int(warm) == (i == 1) and (verdict == "incremental") == (i == 1), (kind, warm, verdict)
        binary, = (tree / "target").glob("**/skyforge-dev/**/sf_probe-*.exe")
        run([binary], tree, settings, required_stdout="test result: ok. 1 passed")
        print(json.dumps(dict(mode="slots", kind=kind, share=share, diagnostic_ms=ms,
                              decision=verdict, workers=0, resume=resume, journal_warm=int(warm))), flush=True)


@contextmanager
def observer(tree, command, env):
    # The same observer owns all descendants throughout this arm, including
    # compiler processes surviving between separate CLI invocations.
    from profile_processes import measure
    ctx = multiprocessing.get_context("spawn")
    caller, child = ctx.Pipe()
    process = ctx.Process(target=measure, args=(child, command, [tree], env))
    process.start()
    child.close()

    def sample(request="wave"):
        caller.send(request)
        if not caller.poll(75):
            raise TimeoutError("missing Job sample")
        if request == "totals":
            return caller.recv()
        row, procs, _ = caller.recv()
        if not procs.get("skyforge-cargo") or not procs.get("rustc/sf_probe"):
            raise RuntimeError(f"prepared compiler missing from Job: {procs}")
        return {k: round(v, 3) for k, v in row.items()}

    try:
        yield sample
    finally:
        with caller:
            if process.is_alive():
                caller.send(False)
        process.join(5)


def probe(root, args):
    tree = root / "project"
    tree.mkdir()
    spool = root / "spool"
    spool.mkdir()
    env = dict(environment(), CARGO_HOME=str(root / "home"), CARGO_INCREMENTAL="1",
               RUST_TEST_THREADS="1", SKYFORGE_BACKEND_JOBS="1", VSLANG="1033",
               TEMP=str(spool), TMP=str(spool), LOCALAPPDATA=str(root / "local"))
    if args.share:
        env["SKYFORGE_COPIES"] = str(tree)
    if args.timing:
        env.pop("SKYFORGE_TRACE")
    else:
        env.update(SKYFORGE_SESSION_TRACE="1", SKYFORGE_TIME_PASSES="1")
    (tree / "Cargo.toml").write_text(
        '[package]\nname="sf_probe"\nversion="0.1.0"\nedition="2021"\n[workspace]\n'
        '[lib]\npath="lib.rs"\n[profile.release]\ncodegen-units=16\n', encoding="ascii")
    edit(tree, 90)
    run(["cargo", "generate-lockfile", "--offline"], tree, env)
    command = [args.launcher.resolve(), *(["share"] if args.share else []),
               "test", "--frozen", "--release", "--lib", "--no-run"]
    target = tree / "target"
    if args.share:
        target /= "skyforge"
    updates = 0
    scratch = None
    last_spool = None
    alternate = None
    # Directly compare identical slots settings with separate targets and
    # session stores. Switching only the receipt policy in one target would
    # itself force a different object namespace on every invocation.
    compare = args.resume and (args.timing or args.stamps)
    samples = {"slots": [], "resume": []} if compare else {"compact": [], args.preset: []}
    if args.stamps:
        samples = {"read": [], "attrs": []}
    if args.reverse:
        samples = dict(reversed(samples.items()))
    restarts = {mode: [] for mode in samples}
    with ExitStack() as stack:
        arms = {}
        for index, mode in enumerate(samples):
            settings = dict(env, SKYFORGE_PORT=str(port()))
            project, output = tree, target
            if compare:
                private = root / f"arm{index}"
                project = private / "project"
                shutil.copytree(tree, project)
                settings.update(CARGO_HOME=str(private / "home"), LOCALAPPDATA=str(private / "local"))
                if args.share:
                    settings["SKYFORGE_COPIES"] = str(project)
                output = project / target.relative_to(tree)
            if mode != "compact":
                settings["SKYFORGE_DEVELOPMENT"] = args.preset
                if args.resume and (not compare or mode == "resume" or args.stamps):
                    settings["SKYFORGE_RESUME_LINK"] = "1"
                if mode == "read":
                    settings["SKYFORGE_LINK_STAMP"] = "read"
                if args.no_prime:
                    settings["SKYFORGE_FIRST_LINK"] = "0"
            sample = stack.enter_context(observer(project, command, settings)) if args.timing else None
            arms[mode] = (settings, sample, output, project)
        # Keep setup, first path transition, reversion and missing ILK out
        # of the steady-state medians. Never infer updates in timing mode.
        edits = [("prime", 90), ("switch", 91)] + [("edit", 92 + i) for i in range(args.rounds)]
        if compare and args.restart:
            edits.extend(("restart", 101 + i) for i in range(args.rounds))
        if not args.timing:
            if args.recover:
                edits += [("replaced_alias", 110), ("old_pair", 111)]
            edits += [("revert", 90), ("missing_ilk", 100)]
            if args.restart:
                edits.append(("restart", 101))
                if args.resume and args.recover:
                    edits.append(("before_exit", 129))
            if args.recover:
                edits += [("new_exe", 121), ("new_ilk", 122), ("live_bytes", 128)]
                if args.resume and args.restart:
                    edits += [("torn_seal", 123), ("after_torn", 124),
                              ("unsealed", 125), ("changed_bytes", 126), ("occupied", 127)]
        for step, (kind, value) in enumerate(edits):
            cold_host = kind in ("before_exit", "restart", "unsealed", "changed_bytes", "torn_seal", "occupied")
            if cold_host:
                if kind == "before_exit":
                    # The previous handoff has been consumed. Change the
                    # live image before shutdown attempts to seal it again.
                    output = arms[args.preset][2]
                    image, = output.glob("skyforge-dev/**/sf_probe-*.exe")
                    rewrite_stub(image)
                if compare:
                    start = {m: sample("totals") for m, (_, sample, _, _) in arms.items()}
                # Wait for real idle expiry outside the timed sample.
                time.sleep(11)
                assert not list(spool.glob("skyforge-objects-*")), "previous owner still active"
                if args.resume and not compare:
                    records = list((root / "local/.skyforge/sessions-v2").glob("links-*.sfl"))
                    assert 1 <= len(records) <= 2
                    active = [path for path in records if path.stat().st_size != 8]
                    if kind == "before_exit":
                        assert not active, "modified output authorized at shutdown"
                        assert all(path.read_bytes() == b"SFLINK05" for path in records)
                    else:
                        book, = active
                        sealed = book.read_bytes()
                        assert sealed[:8] == b"SFLINK05" and len(sealed) > 40
                    if kind == "unsealed":
                        # The new worker must have overwritten the existing
                        # second slot instead of publishing a duplicate.
                        assert book == alternate
                        book.write_bytes(sealed[:-32])
                    elif kind == "torn_seal":
                        # Simulate a collision followed by a vacant first
                        # position and a stale second one for this target.
                        bucket = int(book.stem.removeprefix("links-"), 16)
                        assert bucket % 2 == 0
                        alternate = book.with_name(f"links-{bucket + 1:02x}.sfl")
                        assert not alternate.exists() or alternate.read_bytes() == b"SFLINK05"
                        alternate.write_bytes(sealed[:-1] + bytes([sealed[-1] ^ 1]))
                        book.write_bytes(b"SFLINK05")
                    elif kind == "occupied":
                        # Recreate an abandoned spool. The next launcher
                        # must use a private directory without touching it.
                        last_spool.mkdir()
                        sentinel = last_spool / "prior"
                        sentinel.write_bytes(b"abandoned")
                if compare:
                    stop = {m: sample("totals") for m, (_, sample, _, _) in arms.items()}
            for mode in list(arms) if step % 2 == 0 else reversed(arms):
                settings, sample, target, tree = arms[mode]
                edit(tree, value)
                dev = mode != "compact"
                folder = "skyforge-dev" if dev else "skyforge-session*"
                if kind == "missing_ilk" and dev:
                    db, = target.glob(f"{folder}/**/sf_probe-*.ilk")
                    db.unlink()
                if dev and kind == "replaced_alias":
                    # Replace the directory entry. Never write through an
                    # alias pointing into a finalized compiler session.
                    aliases = sorted(spool.glob("skyforge-objects-*/-h*.o"))
                    assert aliases, "no private slot to replace"
                    for alias in aliases:
                        assert alias.is_file() and not alias.is_symlink()
                        st = alias.stat()
                        tmp = spool / "replacement"
                        with tmp.open("xb") as dst:
                            dst.write(bytes(st.st_size))
                        os.utime(tmp, ns=(st.st_atime_ns, st.st_mtime_ns))
                        tmp.replace(alias)
                if dev and kind == "old_pair":
                    image, = target.glob(f"{folder}/**/sf_probe-*.exe")
                    for path in (image, image.with_suffix(".ilk")):
                        shutil.copy2(root / path.name, path)
                if dev and kind in ("new_exe", "new_ilk"):
                    suffix = "exe" if kind == "new_exe" else "ilk"
                    path, = target.glob(f"{folder}/**/sf_probe-*.{suffix}")
                    old = path.stat()
                    tmp = spool / "replacement"
                    shutil.copy2(path, tmp)
                    tmp.replace(path)
                    new = path.stat()
                    assert new.st_ino != old.st_ino
                    assert (new.st_size, new.st_mtime_ns) == (old.st_size, old.st_mtime_ns)
                if dev and kind in ("changed_bytes", "live_bytes"):
                    path, = target.glob(f"{folder}/**/sf_probe-*.exe")
                    rewrite_stub(path)
                if sample:
                    row = sample()
                    if kind == "edit":
                        samples[mode].append(row)
                    elif kind == "restart":
                        idle = {k: stop[mode][k] - start[mode][k]
                                for k in ("tree_cpu_us", "read_bytes", "write_bytes")}
                        row.update(idle_cpu_ms=idle["tree_cpu_us"] / 1000,
                                   idle_read_mib=round(idle["read_bytes"] / 2**20, 3),
                                   idle_write_mib=round(idle["write_bytes"] / 2**20, 3))
                        restarts[mode].append(row)
                else:
                    ms, log = run(command, tree, settings)
                    if cold_host and "resumed prepared session" in log:
                        raise RuntimeError("restart probe didn't start a new host")
                    if step and not cold_host and not all(marker in log for marker in (
                            "resumed prepared session", "graph_hit=1", "reused=1")):
                        raise RuntimeError(f"lost persistent session: {log[-1800:]}")
                    if ("stable_objects=" in log) != dev or (dev and "stage_reserved=1" not in log):
                        facts = [line for line in log.splitlines() if re.search(
                            r"(?:stage_|msvc |reserved|matching=|retained_objects|development links|checkpoint_step)", line)]
                        raise RuntimeError(f"unexpected LINK staging: {facts}")
                    verdict = decision(log) if dev else "compact"
                    if dev and args.verbose:
                        print(f"LINK step {step} {kind}", file=sys.stderr)
                        for line in log.splitlines():
                            if re.search(r"(?i)lnk\d+|performing full|modules have|incremental link|cannot|changed |checkpoint_step=|anchors=|journal_slot=", line):
                                print(line[:350], file=sys.stderr)
                    if verdict == "ignored" or (kind == "missing_ilk" and verdict == "incremental"):
                        raise RuntimeError(f"unexpected LINK decision: {log[-1800:]}")
                    updates += int(verdict == "incremental" and kind == "edit")
                    row = dict(diagnostic_ms=ms, decision=verdict)
                    if args.preset == "slots" and dev:
                        warm, = re.findall(r"journal_warm=(\d+)", log)
                        row["journal_warm"] = int(warm)
                        stamps = re.findall(r"\blink_stamp_us=(\d+) stamp_read=([01])", log)
                        if args.stamps and kind == "edit":
                            assert len(stamps) == 2 and all(int(flag) == (mode == "read")
                                                           for _, flag in stamps), stamps
                        if len(stamps) == 2:
                            row.update(stamp_before_us=int(stamps[0][0]), stamp_after_us=int(stamps[1][0]))
                        if kind in ("new_exe", "new_ilk", "old_pair", "torn_seal", "missing_ilk", "occupied",
                                    "unsealed", "changed_bytes", "live_bytes", "before_exit"):
                            assert not int(warm) and verdict != "incremental", (kind, row)
                        if args.resume and kind in ("restart", "after_torn"):
                            assert int(warm) and verdict == "incremental", row
                        if kind == "occupied":
                            assert list(last_spool.iterdir()) == [sentinel] and sentinel.read_bytes() == b"abandoned"
                            assert len(list(spool.glob("skyforge-objects-*"))) == 2
                            sentinel.unlink()
                            last_spool.rmdir()
                        elif kind == "changed_bytes":
                            last_spool, = spool.glob("skyforge-objects-*")
                        if args.resume and kind == "restart":
                            assert book.read_bytes() == b"SFLINK05", "handoff was not consumed"
                            row["receipt_bytes"] = len(sealed)
                    if match := re.search(r"(\d+) new modules and (\d+) \(out of (\d+)\)", log):
                        row.update(zip(("added", "changed", "modules"), map(int, match.groups())))
                    for key in ("link_us", "prepare_link_us", "checkpoint_step", "retained_objects",
                                "new_aliases", "equal_aliases", "matching", "refreshed", "anchors"):
                        if match := re.search(rf"\b{key}=(\d+)", log):
                            row[key] = int(match[1])
                    if dev and args.preset == "slots" and "matching" not in row:
                        raise RuntimeError("LINK receipt not used")
                    if args.foreground and dev:
                        leaf, = re.findall(r"scratch_leaf=(\.sf-0[0-9a-f]{23})\b", log)
                        if scratch is None:
                            scratch = target / "skyforge-dev" / leaf
                        assert leaf == scratch.name and not scratch.exists()
                    if kind == "switch" and args.assert_switch and dev and verdict != "incremental":
                        raise RuntimeError("LINK did not confirm an incremental first edit")
                exe, = target.glob(f"{folder}/**/sf_probe-*.exe")
                ilk = exe.with_suffix(".ilk")
                if ilk.is_file() != dev:
                    raise RuntimeError("development and compact target isolation failed")
                if dev and args.recover and kind == "switch":
                    for path in (exe, ilk):
                        shutil.copy2(path, root / path.name)
                run([exe], tree, env, required_stdout="test result: ok. 1 passed")
                print(json.dumps(dict(mode=mode, kind=kind, step=step, share=args.share, prime=not args.no_prime,
                                      resume="SKYFORGE_RESUME_LINK" in settings, reverse=args.reverse,
                                      image_bytes=exe.stat().st_size, ilk_bytes=ilk.stat().st_size if dev else 0,
                                      **row)), flush=True)
                if not sample and dev and kind == "restart" and row.get("retained_objects", 0) < 14:
                    raise RuntimeError("host restart invalidated unchanged codegen units")
        if args.foreground:
            # Both long-lived hosts are still available. Force a third
            # identity through the one-shot path, then resume the original
            # one against the same target. Each must own its link receipt.
            original = arms[args.preset][0]
            fallback = dict(original, SKYFORGE_LINK_RECEIPT="invalid", SKYFORGE_LINK_SLOTS="invalid",
                            SKYFORGE_SESSION_LIMIT="2")
            scratch.mkdir()
            sentinel = scratch / "previous"
            sentinel.write_bytes(b"abandoned")
            for label, settings, value in [("foreground", fallback, 112), ("resume", original, 113)]:
                edit(tree, value)
                ms, log = run(command, tree, settings)
                assert ("prepared session running once" in log) == (label == "foreground"), log[-1200:]
                assert ("resumed prepared session" in log) == (label == "resume"), log[-1200:]
                assert "stage_reserved=1" in log and "matching=" in log
                leaf, = re.findall(r"scratch_leaf=(\.sf-1[0-9a-f]{23})\b", log)
                assert leaf[5:] == scratch.name[5:] and not scratch.with_name(leaf).exists()
                assert list(scratch.iterdir()) == [sentinel] and sentinel.read_bytes() == b"abandoned"
                exe, = target.glob("skyforge-dev/**/sf_probe-*.exe")
                run([exe], tree, env, required_stdout="test result: ok. 1 passed")
                print(json.dumps(dict(mode="slots", kind=label, share=True, diagnostic_ms=ms,
                                      decision=decision(log), occupied_slot_preserved=True)), flush=True)
    if args.recover:
        # Both prepared host slots were occupied by the two controls.
        # Exercise a surviving parent with one-shot compilers only after
        # idle expiry, rather than measuring the busy foreground fallback.
        time.sleep(11)
        assert not list(spool.glob("skyforge-objects-*"))
        if not args.resume:
            assert not list((root / "local/.skyforge/sessions-v2").glob("links-*.sfl"))
        check_fresh_compilers(root, tree, command, env, args.share, args.resume)
    if args.timing:
        for kind, grouped in [("edit", samples), ("restart", restarts)]:
            for mode, rows in grouped.items():
                if rows:
                    summary = {k: round(median(r[k] for r in rows), 3) for k in rows[0]}
                    print(json.dumps(dict(mode=mode, sample=kind, median=summary)), flush=True)
    elif not updates:
        raise RuntimeError("no confirmed incremental update from English LINK diagnostics")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--launcher", type=Path, default=ROOT / "target/experiment/release/skyforge.exe")
    parser.add_argument("--rounds", type=int, choices=range(2, 7), default=3)
    parser.add_argument("--share", action="store_true", help="exercise share test")
    parser.add_argument("--preset", choices=("retained", "slots"), default="retained")
    parser.add_argument("--no-prime", action="store_true", help="old cold path for slots")
    parser.add_argument("--assert-switch", action="store_true", help="require evidence on the first edit")
    parser.add_argument("--recover", action="store_true", help="replace slot names and restore an old EXE/ILK pair")
    parser.add_argument("--resume", action="store_true", help="seal the last LINK input history on clean worker exit")
    parser.add_argument("--restart", action="store_true", help="restart after idle expiry, or time slots vs --resume with --timing")
    parser.add_argument("--foreground", action="store_true", help="exercise a busy host and abandoned stage")
    parser.add_argument("--timing", action="store_true", help="measure Jobs without diagnostics")
    parser.add_argument("--stamps", action="store_true", help="compare data vs attribute opens on warm edits")
    parser.add_argument("--reverse", action="store_true", help="swap setup order and the first arm")
    parser.add_argument("--verbose", action="store_true", help="show local LINK decisions on stderr")
    parser.add_argument("--cpus", type=int, nargs="+")
    args = parser.parse_args()
    if args.stamps and (not args.resume or args.timing or args.restart or args.foreground or args.recover):
        parser.error("--stamps needs a plain --resume diagnostic run")
    if args.resume and args.preset != "slots":
        parser.error("--resume needs --preset slots")
    if args.no_prime and args.preset != "slots":
        parser.error("--no-prime needs --preset slots")
    if args.timing and args.assert_switch:
        parser.error("--assert-switch needs a diagnostic run")
    if args.timing and args.restart and not args.resume:
        parser.error("--timing --restart compares ordinary slots with --resume")
    if args.recover and (args.timing or args.preset != "slots"):
        parser.error("--recover needs diagnostic --preset slots")
    if args.foreground and (args.timing or args.preset != "slots" or not args.share):
        parser.error("--foreground needs diagnostic --preset slots --share")
    if os.name != "nt" or not args.launcher.with_name("skyforge-native-session-v1").is_file():
        parser.error("requires a prepared x64 MSVC --bitcode launcher")
    limit_cpus(args.cpus)
    with tempfile.TemporaryDirectory() as tmp:
        try:
            probe(Path(tmp), args)
        finally:
            time.sleep(11)  # let detached workers exit before removing the disposable fixture
        if args.preset == "slots":
            assert not list((Path(tmp) / "spool").glob("skyforge-objects-*")), "leaked linker slots"
            assert not list((Path(tmp) / "spool").glob("skyforge-link-*.tmp")), "leaked linker receipt"
