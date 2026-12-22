"""Check measured boundaries and reporting without compiling the large fixture."""
import copy
from contextlib import redirect_stderr
from io import StringIO
import json
import os
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import bench_warm
import cpu_profile
import render_scaling
import rotating
import scaling


BASE = Path(__file__).resolve().parents[1] / "docs/results/windows"


class ElfPartialLinks(unittest.TestCase):
    def test_only_consecutive_matches_are_combinable(self):
        from profile_elf import runs

        current = {i: f"{i}" for i in (0, 1, 2, 4, 5, 6, 7, 8, 9, 10, 11)}
        previous = {str(i): h for i, h in current.items()}
        previous["6"] = "changed"
        del previous["10"]
        self.assertEqual(runs(previous, current), [[0, 1, 2], [7, 8, 9]])

    def test_check_sources_and_partial_bytes_on_each_link(self):
        import profile_elf

        def link(cmd, check):
            self.assertTrue(check)
            Path(cmd[cmd.index("-o") + 1]).write_bytes(b"partial")

        with tempfile.TemporaryDirectory() as tmp, patch("profile_elf.subprocess.run", side_effect=link) as cc:
            root = Path(tmp)
            inputs = [root / f"{i}.rcgu.o" for i in range(3)]
            for i, obj in enumerate(inputs):
                obj.write_bytes(bytes([i]))
            args = ["-x", *map(str, inputs), "-o", "output"]
            def prepare(n):
                return profile_elf.prepare(root, args, "lld", n)

            self.assertEqual(prepare(0)[0], args)
            partial, stats = prepare(1)
            self.assertEqual(stats["built"], 1)
            self.assertEqual(partial, ["-x", partial[1], "-o", "output"])
            self.assertEqual(prepare(2)[1]["reused"], 1)
            Path(partial[1]).write_bytes(b"damaged")
            self.assertEqual(prepare(3)[1]["built"], 1)
            inputs[1].write_bytes(b"z")
            self.assertEqual(prepare(4)[0], args)
            self.assertEqual(cc.call_count, 2)

    def test_different_code_and_symbols_are_never_classified_as_reordering(self):
        import struct
        from profile_elf import compare_images

        header = bytearray(64)
        header[:6] = b"\x7fELF\x02\x01"
        struct.pack_into("<Q", header, 40, 64)
        struct.pack_into("<HHH", header, 58, 64, 3, 1)
        names = b"\0.shstrtab\0.symtab\0"
        def section(name, kind, start, size, width=0):
            return struct.pack("<IIQQQQIIQQ", names.index(name), kind, 0, 0, start,
                               size, 0, 0, 1, width)

        prefix = (header + bytes(64) + section(b".shstrtab", 3, 256, len(names))
                  + section(b".symtab", 2, 256 + len(names), 48, 24) + names)
        original = prefix + b"a" * 24 + b"b" * 24 + b"code"
        reordered = prefix + b"b" * 24 + b"a" * 24 + b"code"
        with tempfile.TemporaryDirectory() as tmp:
            left, right = Path(tmp) / "left", Path(tmp) / "right"
            left.write_bytes(original)
            self.assertEqual(compare_images(left, left), "identical")
            right.write_bytes(reordered)
            self.assertEqual(compare_images(left, right), "symbol_order_or_build_id")
            for i in (len(prefix), -1):
                changed = bytearray(reordered)
                changed[i] ^= 1
                right.write_bytes(changed)
                self.assertEqual(compare_images(left, right), "different")


class DwarfReplay(unittest.TestCase):
    def test_hashes_never_span_a_mixed_chunk(self):
        from elf_dwarf import MIB, reusable_chunks

        for low, high, expected in [(MIB, 3*MIB, (1, 3)), (MIB+1, 4*MIB-1, (2, 3)),
                                    (MIB-1, 3*MIB+1, (1, 3))]:
            self.assertEqual(reusable_chunks(SimpleNamespace(end=low, symbols=high)), expected)

    def test_member_order_and_bytes_are_checked(self):
        from elf_dwarf import changed
        base = dict(trace=["a(x)", "a(y)"], files={"1": "same", "a": "before"})
        self.assertEqual(changed(base, dict(base, files={"a": "new", "1": "same"})), ["a"])
        with self.assertRaisesRegex(ValueError, "selection"):
            changed(base, dict(base, trace=base["trace"][::-1]))
        with self.assertRaisesRegex(ValueError, "selection"):
            changed(base, dict(base, files={"1": "same"}))

    def test_reject_unknown_trace_and_missing_compiler_objects(self):
        from elf_dwarf import inputs
        deps = SimpleNamespace(read_text=lambda: "out: \\\n x.o \\\n a.rlib \\\n b.rlib\n\nx.o:\n")
        with self.assertRaisesRegex(ValueError, "archive trace"):
            inputs(deps, "c.rlib(member.o)", ["x.o"], True)
        with self.assertRaisesRegex(ValueError, "ambiguous"):
            inputs(deps, "a.rlib(member.o)", ["x.o", "y.o"], True)
        with patch("elf_dwarf.subprocess.check_output", return_value="10 x\n20 y\n") as scan:
            info, record = inputs(deps, "a.rlib(member.o)", ["x.o"], True)
            self.assertEqual(scan.call_args.kwargs["input"], "x.o\na.rlib\tmember.o\n")
            self.assertEqual(info, dict(inputs=2, members=1, bytes=30))
            self.assertEqual(record["files"], {"0": "x", "a.rlib": "y"})

    def test_byte_comparison_ignores_metadata(self):
        from elf_dwarf import MIB, same_bytes, update
        with tempfile.TemporaryDirectory() as tmp:
            a, b = Path(tmp) / "a", Path(tmp) / "b"
            a.write_bytes(bytes(MIB) + b"0")
            b.write_bytes(a.read_bytes())
            self.assertTrue(same_bytes(a, b))
            st = b.stat()
            b.write_bytes(bytes(MIB) + b"1")
            os.utime(b, ns=(st.st_atime_ns, st.st_mtime_ns))
            self.assertFalse(same_bytes(a, b))
            with self.assertRaisesRegex(ValueError, "private"):
                update(a, a, b)
            with self.assertRaisesRegex(ValueError, "expected x86-64"):
                update(a, b, b)


class ToolchainSelection(unittest.TestCase):
    def test_ambient_profile_and_test_overrides_are_ignored(self):
        from benchmark import clean_environment

        overrides = ("CARGO_TARGET_DIR", "CARGO_BUILD_TARGET", "CARGO_TARGET_X86_64_UNKNOWN_LINUX_GNU_LINKER",
                     "CARGO_PROFILE_TEST_DEBUG", "CARGO_LOG", "RUSTFLAGS", "RUSTC_WRAPPER",
                     "RUST_TEST_THREADS", "RUST_TEST_NOCAPTURE", "MAKEFLAGS", "SKYFORGE_TRACE")
        with patch.dict(os.environ, {key: "ignored" for key in overrides}):
            self.assertTrue(set(clean_environment()).isdisjoint(overrides))

    def test_output_classification_ignores_temp_directory_name(self):
        from check_persistent import prepared_output

        tree = Path("skyforge-dev-machine/skyforge-session-temp/copy")
        self.assertFalse(prepared_output(tree, tree / "target/debug/deps/test-123"))
        self.assertTrue(prepared_output(tree, tree / "target/skyforge-session/id/debug/deps/test-123"))
        self.assertTrue(prepared_output(tree, tree / "target/skyforge/skyforge-dev/id/release/deps/test-123"))

    def test_selects_the_installed_channel_for_direct_cargo(self):
        from benchmark import select_installed_toolchain

        home = Path.cwd() / "fixture with spaces"
        selected = "1.100.1-x86_64-unknown-linux-gnu"
        env = dict(RUSTUP_TOOLCHAIN="1.100.1", RUSTUP_HOME="wrong", CARGO_CACHE_RUSTC_INFO="0")
        select_installed_toolchain(env, home / "toolchains" / selected / "bin/rustc")
        self.assertEqual(env, dict(RUSTUP_HOME=str(home), RUSTUP_TOOLCHAIN=selected))
        with self.assertRaisesRegex(RuntimeError, "expected a toolchain"):
            select_installed_toolchain({}, Path("relative/bin/rustc"))


class FixtureIsolation(unittest.TestCase):
    def test_fixture_can_publish_another_version_without_replacing_the_first(self):
        from check_graph import sparse_fixture

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            index, _ = sparse_fixture(root)
            first, = root.rglob("*.crate")
            original, listed = first.read_bytes(), index.read_bytes()
            sparse_fixture(root, b"pub const NEXT: u32 = 1;", version="1.0.1")
            self.assertTrue(index.read_bytes().startswith(listed))
            self.assertEqual(len(list(root.rglob("*.crate"))), 2)
            with self.assertRaisesRegex(ValueError, "duplicate version"):
                sparse_fixture(root, b"unexpected replacement")
            self.assertEqual(original, first.read_bytes())

    def test_refork_only_moves_private_peer_and_keeps_old_snapshots(self):
        from profile_processes import PeerHistory

        def put(tree):
            session = tree / "rg-abc/s-1"
            session.mkdir(parents=True)
            (session / "work-products.bin").write_bytes(b"w")
            (session / "a.o").write_bytes(b"object")
            return session

        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp).resolve() / "home"
            unit = home / "skyforge/v3/copies-one/unit-a"
            base = put(unit / "base-cwd-v1")
            producer = put(unit / "tree-a.cwd-v1")
            history = PeerHistory(home, "rg")
            with self.assertRaisesRegex(RuntimeError, "refusing"):
                history.refork(1)
            peer = unit / "tree-b.cwd-v1"
            put(peer)
            self.assertEqual(history.observe(), dict(objects=1, linked=0, identical=1))
            history.refork(1)
            self.assertFalse(peer.exists())
            self.assertTrue((home / "saved-peer-1/rg-abc/s-1/a.o").exists())
            next_peer = put(peer)
            with self.assertRaisesRegex(RuntimeError, "refusing"):
                history.refork(1)
            for session in (base, producer, next_peer):
                self.assertEqual((session / "a.o").read_bytes(), b"object")

    def test_paired_ripgrep_copies_use_separate_sources_and_stores(self):
        from profile_processes import project_copies
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            origin = root / "a0"
            project = scaling.oss.PROJECTS["ripgrep"]
            source = origin / project.source
            source.parent.mkdir(parents=True)
            original = project.needle + "\n"
            source.write_bytes(original.encode())
            (origin / "Cargo.lock").write_bytes(b"lock")
            # A directory stands in for HomebrewFormula on hosts without
            # permission to create symlinks. Neither form should be copied.
            (origin / "HomebrewFormula").mkdir()
            for part in ("cache", "index"):
                (root / "home/registry" / part).mkdir(parents=True)
            args = SimpleNamespace(fixture=root, share=True)
            info = {"project": "ripgrep"}
            files = "\0".join((project.source, "HomebrewFormula"))
            with (patch("scaling.load", return_value=(info, project, original, [origin])),
                  patch("scaling.environment", return_value={}),
                  patch("oss.command", return_value=files)):
                for n, arm in enumerate(("control", "candidate")):
                    if n:
                        scaling.edit(origin, project, original, "000000")
                    prior = source.read_bytes()
                    trial = root / arm
                    tree = trial / "copy"
                    settings = {}
                    _, _, [edit] = project_copies(trial, args, settings, [tree])
                    self.assertEqual(Path(settings["CARGO_HOME"]), trial / "home")
                    self.assertFalse((tree / "HomebrewFormula").exists())
                    self.assertFalse((tree / "skyforge.expected").exists())
                    self.assertEqual((tree / project.source).read_text(), original)
                    edit(n)
                    self.assertEqual(source.read_bytes(), prior)
            self.assertEqual((root / "control/copy/skyforge.expected").read_text(), "0003e8")
            self.assertEqual((root / "candidate/copy/skyforge.expected").read_text(), "0003e9")

    def test_private_itoa_copy_starts_from_the_pinned_source(self):
        from check_persistent import itoa
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            project = scaling.oss.PROJECTS["itoa"]
            source = root / "base" / project.source
            source.parent.mkdir(parents=True)
            original = project.needle + "\n"
            source.write_bytes(original.encode())
            sibling = root / "a0"
            (sibling / "src").mkdir(parents=True)
            (sibling / "tests").mkdir()
            for name in ("Cargo.toml", "Cargo.lock", project.source, "skyforge.expected"):
                (sibling / name).write_bytes(b"prior edit")
            tree = root / "trial"
            tree.mkdir()
            with (patch("scaling.load", return_value=({}, project, original, [sibling])),
                  patch("scaling.environment", return_value={})):
                update = itoa(tree, root)
            self.assertFalse((tree / "skyforge.expected").exists())
            update(0)
            update(1)
            self.assertEqual((tree / "skyforge.expected").read_text(), "0003e9")
            self.assertEqual((sibling / project.source).read_bytes(), b"prior edit")
            self.assertEqual((sibling / "skyforge.expected").read_bytes(), b"prior edit")
            self.assertEqual(source.read_bytes(), original.encode())
            (tree / project.source).write_bytes(b"local change")
            with self.assertRaisesRegex(RuntimeError, "unexpected edit"):
                update(2)
            masks = root / "masks"
            masks.mkdir()
            (sibling / project.tests).write_bytes(b"")
            with (patch("scaling.load", return_value=({}, project, original, [sibling])),
                  patch("scaling.environment", return_value={})):
                change = itoa(masks, root, mask=True)
            for i in range(4):
                change(i)
                mask = (17, 16, 19)[i % 3]
                self.assertIn(f"(a ^ {mask})", (masks / project.source).read_text())
                offset = (ord("5") ^ mask) % 3
                self.assertEqual((masks / "skyforge.expected").read_bytes(), b"54123789"[offset:offset + 6])
            self.assertEqual(source.read_bytes(), original.encode())


class LinuxAccounting(unittest.TestCase):
    def test_registry_counts_are_measured_only_for_serial_setup(self):
        from unittest.mock import MagicMock
        from profile_processes import measure
        channel = MagicMock()
        channel.recv.side_effect = [1, "wave", False]
        meter = MagicMock()
        meter.finish.return_value = dict(tree_cpu_us=12000, user_cpu_us=11000,
                                         kernel_cpu_us=1000, cgroup_peak_bytes=8192)
        log = ("skyforge: session cycle=1 registry_candidates=3 registry_hits=1 "
               "registry_stores=2 registry_waits=0\n")
        with patch("profile_processes.run", side_effect=[(19, log), (9, "")]):
            measure(channel, ["skyforge", "--no-run"], [Path("a")],
                    {"SKYFORGE_REGISTRY_DEBUG": "1", "SKYFORGE_SESSION_TRACE": "1"}, linux=meter)
        setup, warm = [item.args[0][0] for item in channel.send.call_args_list]
        self.assertEqual(setup["registry_candidates"], 3)
        self.assertEqual(setup["registry_hits"], 1)
        self.assertEqual(setup["registry_stores"], 2)
        self.assertNotIn("registry_hits", warm)

    def test_linux_study_commands(self):
        with tempfile.TemporaryDirectory() as tmp:
            args = SimpleNamespace(study="local", project="cargo", root=Path(tmp), batch=2,
                                   widths=[3], rounds=6, first_edit=100, prepared=False,
                                   incremental_link=False, timeline=False, disk_profile=False,
                                   worktrees_root=None, control="cargo", copies=True,
                                   linux_cgroup=True, edit_pattern="module", link_jobs=5,
                                   cgu_groups="caller", lld_jobs=4)
            with (patch.object(bench_warm, "sys", SimpleNamespace(platform="linux", executable="python",
                                                                   stderr=StringIO())),
                  patch("bench_warm.shutil.which", return_value="/usr/bin/systemd-run"),
                  patch("bench_warm.subprocess.run") as run, patch("scaling.summaries", return_value=()),
                  patch("scaling.launcher"),
                  patch.object(Path, "is_file", return_value=True)):
                bench_warm.bench(args)
            prepare, prime, timed, storage = [call.args[0][3:] for call in run.call_args_list]
            self.assertIn("--copies", prepare)
            self.assertIn("--linux-cgroup", timed)
            self.assertNotIn("--cpu-profile", timed)
            self.assertEqual(timed[timed.index("--link-jobs") + 1], "5")
            self.assertEqual(timed[timed.index("--lld-jobs") + 1], "4")
            self.assertEqual(timed[timed.index("--cgu-groups") + 1], "caller")
            self.assertEqual(timed[timed.index("--edit-pattern") + 1], "module")
            for step in (prepare, prime, storage):
                self.assertNotIn("--linux-cgroup", step)
                self.assertNotIn("--link-jobs", step)

    def test_scoped_memory_ceiling_and_pressure(self):
        from contextlib import ExitStack
        from profile_scope import Observer
        with (tempfile.TemporaryDirectory() as tmp, patch("compare.subprocess.Popen") as spawn,
              patch("os.sched_getaffinity", return_value={3}, create=True),
              patch("os.sysconf", return_value=100, create=True), ExitStack() as stack):
            proc = spawn.return_value
            proc.wait.return_value = 0
            proc.stdout.readline.return_value = json.dumps([tmp, 44, [3]])
            folder = Path(tmp)
            files = {"memory.max": str(512 * 2**20), "memory.swap.max": "0", "cgroup.procs": "44",
                     "memory.events": "max 3\noom_kill 0\n", "memory.stat": "", "memory.current": "100"}
            for name, value in files.items():
                (folder / name).write_text(value)

            def scope():
                return Observer(stack, "cargo", {}, ["cargo"], [folder], 10, memory_mib=512)

            observer = scope()
            command = spawn.call_args.args[0]
            self.assertIn("MemoryMax=512M", command)
            self.assertIn("MemorySwapMax=0", command)
            result = observer.wait_for_shutdown()
            self.assertEqual(result["limit_events"], 3)
            self.assertEqual(result["oom_kills"], 0)
            for name in ("memory.max", "memory.swap.max"):
                (folder / name).write_text("max")
                with self.assertRaisesRegex(RuntimeError, "unexpected memory limits"):
                    scope()
                (folder / name).write_text(files[name])

    def test_wave_counters(self):
        from linux_meter import LinuxMeter
        with tempfile.TemporaryDirectory() as tmp:
            meter = LinuxMeter.__new__(LinuxMeter)
            meter.folder = Path(tmp)
            cpu = meter.folder / "cpu.stat"
            cpu.write_text("usage_usec 120\nuser_usec 90\nsystem_usec 30\n")
            with (meter.folder / "memory.peak").open("w+") as peak:
                meter.peak = peak
                meter.start()
                peak.seek(0)
                peak.write("4096")
                cpu.write_text("usage_usec 180\nuser_usec 140\nsystem_usec 40\n")
                self.assertEqual(meter.finish(), dict(tree_cpu_us=60, user_cpu_us=50,
                                                     kernel_cpu_us=10, cgroup_peak_bytes=4096))

    def test_fixture_counts_use_recorded_host(self):
        self.assertEqual(scaling.cargo_tests("Linux-6.18-x86_64"), 186)
        self.assertEqual(scaling.cargo_tests("Windows-11"), 187)

    def test_linux_data(self):
        path = BASE.parent / "linux/cargo-default-3.jsonl"
        rows = list(scaling.summaries(path))
        self.assertEqual(len(rows), 9)
        self.assertTrue(all(r["cpu_s"] > 0 and r["cgroup_peak_gib"] > 0 for r in rows))
        header, first, *others = path.read_text(encoding="utf-8").splitlines()
        sample = json.loads(first)
        del sample["cgroup_peak_bytes"]
        with tempfile.TemporaryDirectory() as tmp:
            copy_path = Path(tmp) / path.name
            copy_path.write_text("\n".join([header, json.dumps(sample), *others]), encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "Linux scope counters"):
                list(scaling.summaries(copy_path))


class Scaling(unittest.TestCase):
    def test_release_commands_keep_same_workload(self):
        self.assertEqual(len(set(scaling.ALL_TARGETS.values())), len(scaling.ALL_TARGETS))
        for project in scaling.oss.PROJECTS.values():
            args = scaling.command(project)[1:]
            self.assertIn("--no-run", args)
            for mode, prefix in (("cargo", ["cargo"]), ("sccache", ["cargo"]),
                                 ("cli", ["installed"]), ("share", ["installed", "share"]),
                                 ("prepared", [scaling.PREPARED])):
                self.assertEqual(scaling.invocation(project, mode, "installed"), prefix + args)

    def test_share_uses_whole_copy_cohort(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            trees = [str(root / f"a{i}") for i in range(4)]
            (root / "manifest.json").write_text(json.dumps(dict(copies=True, trees=trees)))
            env = {}
            scaling.configure("share", root, None, env)
            self.assertEqual(env["SKYFORGE_COPIES"].split(os.pathsep), trees)
            self.assertEqual(env["CARGO_TARGET_DIR"], "target/skyforge")

    def test_stock_measurements(self):
        import bench_seeds as seeds
        self.assertEqual(list(seeds.design(7, 2, "borrowed")),
                         [("fork", 7), ("borrowed", 8), ("borrowed", 7), ("fork", 8)])
        sample = dict(seed_prepare_us=120, metadata_borrowed_bytes=12345)
        row = dict(graph_reads=[], selections=[None], private_checkpoints=1, preparation=[sample])
        seeds.check_stock(row, 1, "borrowed", 12345)
        for changes in (dict(graph_reads=[{}]), dict(selections=[]), dict(private_checkpoints=0),
                        dict(preparation=[dict(sample, seed_prepare_us=-1)]),
                        dict(preparation=[dict(sample, metadata_borrowed_bytes=100)])):
            with self.assertRaises(ValueError):
                seeds.check_stock(dict(row, **changes), 1, "borrowed", 12345)
        with self.assertRaises(ValueError):
            seeds.check_stock(row, 1, "fork", 12345)
        transfers = dict(seed_copied_bytes=42, seed_bitcode_bytes=230, seed_bitcode_links=3)
        details = dict(row, seed_transfers=[transfers])
        seeds.check_stock(details, 1, "borrowed", 12345, transfers)
        for change in ([], [None], [dict(transfers, seed_bitcode_links=4)]):
            with self.assertRaises(ValueError):
                seeds.check_stock(dict(row, seed_transfers=change), 1, "borrowed", 12345, transfers)
        with self.assertRaises(ValueError):
            seeds.check_stock(details, 1, "borrowed", 12345)

    def test_only_first_use_of_shared_bitcode_can_queue(self):
        import bench_seeds as seeds
        source = BASE / "tuning/guard256-queue4jobs3.jsonl"
        fork, borrow = seeds.summaries(source)
        self.assertNotIn("setup_wait_ms", fork)
        self.assertGreater(borrow["setup_wait_ms"], 0)
        data = [json.loads(line) for line in source.read_bytes().splitlines()]
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "bad-grant.jsonl"
            for i, change in ((0, dict(queue_seeds=False)), (1, dict(seed_wait_us=[1, 2, 3])),
                              (2, dict(seed_wait_us=[3])), (2, dict(seed_wait_us=[0, 1, False])),
                              (2, dict(seed_wait_us=[1, 2, -1])), (2, dict(seed_wait_us=None))):
                bad = data.copy()
                bad[i] = dict(data[i], **change)
                path.write_text("\n".join(map(json.dumps, bad)), encoding="utf-8")
                with self.assertRaises(ValueError):
                    list(seeds.summaries(path))

    def test_seed_follow_up_needs_a_warm_private_candidate(self):
        import bench_seeds as seeds
        source = BASE / "tuning/guard256-thin-warm3.jsonl"
        results = list(seeds.summaries(source))
        self.assertEqual([r["mode"] for r in results], ["fork", "borrowed"])
        self.assertTrue(all(r["warm_wall_s"] > 0 for r in results))
        data = [json.loads(line) for line in source.read_bytes().splitlines()]
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "incomplete.jsonl"
            warm = data[1]["follow_up"]
            for bad in (dict(private_candidates=2), dict(seed_preparations=1), dict(edit=data[1]["edit"]),
                        dict(donor_unchanged=False), dict(tests_sha256="0" * 64)):
                data[1]["follow_up"] = dict(warm, **bad)
                path.write_text("\n".join(map(json.dumps, data)), encoding="utf-8")
                with self.assertRaises(ValueError):
                    list(seeds.summaries(path))

    def test_frontend_tables(self):
        for name, values, invalid in (("bridge", [1, 4, 5, 7, 2, 7], ("streams", "spans")),
                                      ("decoded", [3, 4, 20, 9, 16], ("roots", "spans"))):
            row = dict(zip(scaling.TABLE_FIELDS[name], values, strict=True))
            scaling.check_tables(name, [row], 1, "verify")
            for rows in ([], [None], [row, row], [dict(row, extra=0)],
                         [dict(row, **{next(iter(row)): True})],
                         [dict(row, **{next(reversed(row)): 0})]):
                with self.assertRaises(ValueError):
                    scaling.check_tables(name, rows, 1, "verify")
            row[next(reversed(row))] = 0
            scaling.check_tables(name, [row], 1, "both")
            for mode in invalid:
                with self.assertRaises(ValueError):
                    scaling.check_tables(name, [row], 1, mode)

    def test_standalone_metadata(self):
        feature = "sysroot_view"
        sample = dict(zip(scaling.TABLE_FIELDS[feature], [4, 3, 3, 1, 70000, 30, 2000, 2001], strict=True))
        scaling.check_tables(feature, [sample], 1, "verify")
        scaling.check_tables(feature, [dict(sample, sysroot_verified=0)], 1, "read")
        for change in (dict(sysroot_read=4), dict(sysroot_verified=2), dict(sysroot_bytes=0),
                       dict(sysroot_files=-1), dict(sysroot_fallback=True)):
            with self.assertRaises(ValueError):
                scaling.check_tables(feature, [dict(sample, **change)], 1, "verify")
        with self.assertRaises(ValueError):
            scaling.check_tables(feature, [sample], 1, "control")

    def test_syntax_walk_accounting(self):
        for name, verified, reused in (
                ("leaf_index", [37, 20, 20, 0, 20, 1, 12000], [37, 20, 0, 20, 0, 1, 10000]),
                ("move_scan", [37, 20, 20, 0, 100], [37, 20, 0, 20, 80])):
            for mode, values in (("verify", verified), ("reuse", reused)):
                sample = dict(zip(scaling.TABLE_FIELDS[name], values, strict=True))
                scaling.check_tables(name, [sample], 1, mode)
                for bad in (values[:1] + [38] + values[2:], values[:3] + [1] + values[4:]):
                    invalid = dict(zip(scaling.TABLE_FIELDS[name], bad, strict=True))
                    with self.assertRaises(ValueError):
                        scaling.check_tables(name, [invalid], 1, mode)
        replay = dict(zip(scaling.TABLE_FIELDS["leaf_index"], [20, 10, 0, 0, 10, 0, 100], strict=True))
        scaling.check_tables("leaf_index", [replay], 1, "reuse")
        with self.assertRaises(ValueError):
            scaling.check_tables("leaf_index", [dict(replay, leaf_complete=1)], 1, "reuse")

    def test_recycled_inputs_require_complete_checkpoints(self):
        feature = "recycle_inputs"
        fields = scaling.TABLE_FIELDS[feature]
        sample = dict(zip(fields, [1, 65, 61, 0, 0, 100, 1, 8], strict=True))
        empty = dict.fromkeys(fields, 0)
        ordinary = dict(empty, recycle_fallback=1)
        scaling.check_tables(feature, [sample, empty, ordinary], 3, "1")
        row = dict(checkpoint_steps=[0, 1, 0], object_batches=[dict(batched_cgus=62)] * 3,
                   recycle_inputs=[sample, empty, ordinary])
        scaling.check_recycled_inputs(row)
        for change in (dict(recycle_claimed=0), dict(recycle_fallback=1), dict(recycled_bitcode=4097),
                       dict(recycle_discard=True), dict(recycle_missed=-1), dict(recycle_moved=8193)):
            with self.assertRaises(ValueError):
                scaling.check_tables(feature, [dict(sample, **change)], 1, "1")
        discard = dict(empty, recycle_discard=1, recycle_claimed=1)
        for bad in (dict(checkpoint_steps=[1, 1, 0]), dict(object_batches=[None] * 3),
                    dict(recycle_inputs=[sample, empty, discard])):
            with self.assertRaises(ValueError):
                scaling.check_recycled_inputs(dict(row, **bad))

    def test_foreign_lookups_are_verified_per_compiler(self):
        fields = scaling.TABLE_FIELDS["lookups"]
        sample = dict(zip(fields, (80, 35, 40, 40, 21, 630, 16, 480, 16), strict=True))
        # Driver phase timings already use the lookup_calls prefix.
        trace = ("skyforge: measurements lookup_calls=2 lookup_us=45\n"
                 "skyforge: measurements " + " ".join(f"{k}={v}" for k, v in sample.items()))
        self.assertEqual(scaling.measurement(trace, *fields), sample)
        valid = dict(sample, defpath_verified=0, import_verified=0)
        scaling.check_tables("lookups", [sample], 1, "verify")
        scaling.check_tables("lookups", [valid], 1, "reuse")
        scaling.check_tables("lookups", [dict.fromkeys(fields, 0)], 1, "control")
        for change in (dict(defpath_verified=39), dict(import_verified=15), dict(defpath_calls=74),
                       dict(defpath_fills=2049, defpath_calls=3000), dict(defpath_fills=0),
                       dict(import_saved_slots=631), dict(import_calls=12)):
            with self.assertRaises(ValueError):
                scaling.check_tables("lookups", [dict(sample, **change)], 1, "verify")
        with self.assertRaises(ValueError):
            scaling.check_tables("lookups", [valid], 1, "control")

    def test_detached_object_validation(self):
        feature = "unify_objects"
        sample = dict(unify_checked=3, unify_objects=2, unify_bytes=4097)
        empty = dict.fromkeys(sample, 0)
        scaling.check_tables(feature, [sample, empty], 2, "1")
        for changes in (dict(unify_checked=1), dict(unify_objects=0), dict(unify_bytes=1),
                        dict(unify_checked=513), dict(unify_bytes=(64 << 20) + 1)):
            with self.assertRaises(ValueError):
                scaling.check_tables(feature, [dict(sample, **changes)], 1, "1")
        batch = dict(batched_cgus=5, equal_aliases=3)
        retired = dict(recycle_claimed=1, recycled_objects=3, recycle_discard=0)
        row = dict(checkpoint_steps=[0], object_batches=[batch], recycle_inputs=[retired],
                   unify_objects=[sample])
        scaling.check_recycled_inputs(row)
        for bad in (dict(object_batches=[dict(batch, equal_aliases=2)]),
                    dict(recycle_inputs=[dict(retired, recycled_objects=4)]),
                    dict(recycle_inputs=[dict(retired, recycle_claimed=0)])):
            with self.assertRaises(ValueError):
                scaling.check_recycled_inputs(dict(row, **bad))

    def test_external_module_costs(self):
        feature = "module_profile"
        sample = dict(zip(scaling.TABLE_FIELDS[feature], [2, 800, 3, 7, 15, 4, 9, 20, 1], strict=True))
        scaling.check_tables(feature, [sample], 1, "1")
        for change in (dict(module_files=0), dict(frontend_us=9), dict(module_cycles_valid=0),
                       dict(frontend_cycles=12), dict(module_cycles_valid=True)):
            with self.assertRaises(ValueError):
                scaling.check_tables(feature, [dict(sample, **change)], 1, "1")

    def test_resolver_reservations_are_bounded(self):
        fields = scaling.TABLE_FIELDS["capacity"]
        row = dict(zip(fields, (1 << 21, 1 << 22, 1 << 18, 401000, 8192, 9000,
                                32768, 27200, 8192, 4125), strict=True))
        scaling.check_tables("capacity", [row], 1, "all")
        for change in (dict(partial_hint=1 << 19), dict(initial_nodes=10), dict(block_hint=True),
                       dict(owner_hint=-1), dict(final_nodes=42), dict(pattern_hint=65536)):
            with self.assertRaises(ValueError):
                scaling.check_tables("capacity", [dict(row, **change)], 1, "all")
        for mode in ("measure", "partial", "unknown"):
            with self.assertRaises(ValueError):
                scaling.check_tables("capacity", [row], 1, mode)

    def test_crate_hashes(self):
        from dependency_hashes import changed, decode
        base = "example-0123456789abcdef"
        upstream = "other-0123456789abcdef"
        head = f"name {base}\nhash {'0' * 32} stable\n=External Dependencies=\n"
        edge = f"1 {upstream} hash {'a' * 32} host_hash None\n"
        pair = decode(head + edge)
        self.assertIsNone(changed(pair, pair))
        different = head.replace("0" * 32, "1" * 32)
        self.assertEqual(changed(pair, decode(different + edge))["changed_inputs"], [])
        self.assertEqual(changed(pair, decode(different))["changed_inputs"], [upstream])
        for broken in (head + edge + edge, head + "missing fields", edge, head.replace("name", "unknown")):
            with self.assertRaises(ValueError):
                decode(broken)
        with self.assertRaises(ValueError):
            changed(pair, decode(head.replace(base, upstream)))

    def test_identical_digest_and_identical_file_are_different_counts(self):
        from dependency_hashes import byte_totals, content_inventory
        with tempfile.TemporaryDirectory() as folder:
            base = Path(folder).resolve()
            trees = [base / str(i) for i in range(3)]
            outputs = [tree / "target/a/release/build/name/identity/out" for tree in trees]
            for i, out in enumerate(outputs):
                out.mkdir(parents=True)
                (out / "libfoo.rmeta").write_bytes(b"abc")
                (out / "libfoo.rlib").write_bytes(bytes([i]) * 5)
            (outputs[1] / "libfoo.rmeta").unlink()
            (outputs[1] / "libfoo.rmeta").hardlink_to(outputs[0] / "libfoo.rmeta")
            entries = [content_inventory(t, "cargo") for t in trees]
            with patch.object(Path, "read_bytes", side_effect=AssertionError("expected a streaming hash")):
                meta = byte_totals(entries, ".rmeta")
            self.assertEqual(meta, dict(files_per_tree=1, paths=3, identities=2, contents=1,
                                        same_in_every_tree=1, common_bytes_per_tree=3, logical_bytes=9,
                                        bytes_by_identity=6, bytes_by_digest=3, already_shared_bytes=3,
                                        duplicate_bytes=3))
            libs = byte_totals(entries, ".rlib")
            self.assertEqual(libs["same_in_every_tree"], 0)
            self.assertEqual(libs["duplicate_bytes"], 0)
            with self.assertRaises(ValueError):
                byte_totals(entries + [{}], ".rmeta")
            with patch.object(scaling, "sha", side_effect=lambda path: path.write_bytes(b"changed")):
                with self.assertRaisesRegex(ValueError, "changed during audit"):
                    byte_totals(entries, ".rlib")

    def test_seed_pairs(self):
        import bench_seeds as seeds
        self.assertEqual(list(seeds.design(12, 4)), [
            ("fork", 12), ("direct", 13), ("direct", 12), ("fork", 13),
            ("direct", 14), ("fork", 15), ("fork", 14), ("direct", 15)])
        trace = ("skyforge: measurements observed_cgus=7 observed_green=5\n"
                 "skyforge: previous red path 2 CompileCodegenUnit.unknown\n")
        self.assertEqual(seeds.causes(trace)["observed_green"], 5)
        with self.assertRaises(ValueError):
            seeds.causes(trace.replace("path 2", "path 1"))
        extra = ("skyforge: previous red input 3 CompileCodegenUnit.optimized_mir\n"
                 "skyforge: measurements inspected_units=2 assembly_units=1 unknown_units=0\n"
                 "skyforge: measurements thin_generated=2 thin_reoptimized=1 thin_restored=4 "
                 "thin_equal=2 thin_same_key=1 thin_checked=1 thin_identical=1\n")
        row = seeds.causes(trace + extra)
        self.assertEqual(row["thin"]["thin_checked"], 1)
        for wrong in ("input 3", "thin_identical=1", "thin_same_key=1", "thin_generated=2", "assembly_units=1"):
            with self.assertRaises(ValueError):
                seeds.causes(trace + extra.replace(wrong, wrong[:-1] + "8"))
        data = BASE / "tuning/direct256-away3.jsonl"
        fork, direct = seeds.summaries(data)
        self.assertEqual((fork["mode"], direct["mode"]), ("fork", "direct"))
        self.assertEqual(fork["pairs"], direct["pairs"])
        self.assertFalse(fork["include_producer"])
        header, *rows = map(json.loads, data.read_bytes().splitlines())
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "seed.jsonl"

            def reject(samples):
                path.write_text("\n".join(map(json.dumps, [header, *samples])), encoding="utf-8")
                with self.assertRaises(ValueError):
                    list(seeds.summaries(path))

            reject(rows[:-1])
            reject([rows[1], rows[0], *rows[2:]])
            for invalid in (dict(edit=5), dict(donor_unchanged=False), dict(same_object=10000),
                            dict(tests_sha256="a" * 64), dict(tests_passed=0), dict(selections=[None] * 3),
                            dict(graph_reads=None), dict(shared_native_bytes=-1), dict(events_us=[])):
                reject([rows[0], dict(rows[1], **invalid), *rows[2:]])

    def test_process_label_uses_command_line_only_for_rustc(self):
        def exited():
            raise OSError("process already exited")

        self.assertEqual(cpu_profile.label(r"C:\tools\LINK.EXE", exited), "link")
        self.assertEqual(cpu_profile.label(r"C:\tree\build-script-main.exe", exited), "build-script")
        self.assertEqual(cpu_profile.label(r"C:\dir\π.exe", exited), "other")
        self.assertEqual(cpu_profile.label("rustc.exe", lambda: ["rustc", "@file"]), "rustc/@file")
        self.assertEqual(cpu_profile.label("skyforge-rustc.exe", lambda: ["rustc", "--crate-name", "cargo"]),
                         "rustc/cargo")
        with self.assertRaises(OSError):
            cpu_profile.label("rustc.exe", exited)

    def test_rotate_geometry(self):
        for index in range(3):
            for reshape in (False, True):
                last = [f"0040{index:02x}"] * 3
                mask = 0
                for trial in range(25):
                    if trial:
                        site = ([0, 0, 1, 1, 2, 2][(trial - 1) % 6] + index) % 3
                        self.assertEqual(rotating.site(index, trial), site)
                        last[site] = f"{64 + trial:04x}{index:02x}"
                        if reshape:
                            mask ^= 1 << site
                    self.assertEqual(rotating.values(index, 64, trial, reshape), (last, mask))
        for n in (1, 3, 5, 10):
            self.assertEqual([rotating.module_tree(n, t) for t in range(1, 4 * n + 1)],
                             [i for i in range(n) for _ in range(2)] * 2)
        with self.assertRaises(ValueError):
            rotating.module_tree(3, 0)

    def test_rotation_restores_fixture_and_refuses_unrelated_changes(self):
        with tempfile.TemporaryDirectory() as tmp:
            base, tree = Path(tmp).resolve() / "base", Path(tmp).resolve() / "tree"
            p = scaling.oss.PROJECTS["cargo"]
            sources = (p.source, rotating.SPAN, rotating.URL)
            original = p.needle + "\n}\n"
            contents = {p.source: (p.replacement.replace("@value", "000000") + "\n}\n").encode(),
                        rotating.SPAN: b'    let factor = match right {\n        "second" | "seconds" => 1,\n    };\n}\n',
                        rotating.URL: b'        let mut url = url.clone();\n        Ok(CanonicalUrl(url))\n    }\n}\n',
                        p.tests: p.assertion.encode(), "skyforge.expected": b"000000"}
            for root in (tree, base):
                (root / "src/util").mkdir(parents=True)
                for name, data in contents.items():
                    (root / name).write_bytes(data)

            def state():
                return {name: (tree / name).read_bytes() for name in contents}

            for pattern in ("rotate", "reshape", "extract", "module"):
                with rotating.rotation(base, tree, p, original, 0, 10, pattern) as stage:
                    stage(0)
                    before = state()
                    for t in range(1, 9):
                        stage(t)
                        after = state()
                        self.assertEqual([name for name in sources if after[name] != before[name]],
                                         [sources[rotating.site(0, t)]])
                        self.assertEqual(all(len(before[n]) == len(after[n]) for n in sources),
                                         pattern not in ("extract", "module"))
                        for i, name in enumerate(sources):
                            has_module = pattern == "module" and t % 2 == 1 and i == rotating.site(0, t)
                            self.assertEqual(b"mod implementation {" in after[name], has_module)
                            self.assertEqual(b"implementation::" in after[name], has_module)
                            self.assertEqual(b"pub(super) fn" in after[name], has_module)
                        self.assertEqual(after[p.tests], before[p.tests])
                        stage(t)
                        self.assertEqual(state(), after)
                        before = after
                self.assertEqual(state(), contents)
            for index in range(3):
                with rotating.rotation(base, tree, p, original, index, 10, "mixed", 3) as stage:
                    stage(0)
                    before = state()
                    for t in range(1, 13):
                        stage(t)
                        after = state()
                        site = sources[rotating.site(index, t)]
                        self.assertEqual([s for s in sources if after[s] != before[s]], [site])
                        active = index == ((t - 1) // 2) % 3
                        self.assertEqual(len(after[site]) != len(before[site]), active)
                        self.assertEqual(b"mod implementation {" in after[site], active and t % 2 == 1)
                        self.assertEqual(after[p.tests], before[p.tests])
                        before = after
                self.assertEqual(state(), contents)
            with self.assertRaisesRegex(RuntimeError, "unexpected benchmark edit"):
                with rotating.rotation(base, tree, p, original, 0, 10, "reshape") as stage:
                    stage(1)
                    (tree / rotating.SPAN).write_bytes(b"another edit")
            self.assertEqual(state(), {**contents, rotating.SPAN: b"another edit"})

    def test_delta_graph_writes(self):
        absent = dict(delta_claimed=0, delta_views=0, delta_matched_bytes=0, delta_changed_bytes=0,
                      delta_fallback=1)
        stream = dict(absent, delta_claimed=1, delta_fallback=0,
                      graph_bytes=12000, graph_written=2000, graph_verified=0)
        window = dict(stream, delta_views=1, delta_matched_bytes=10000, delta_changed_bytes=2000)
        verified = dict(window, graph_verified=1)
        scaling.check_deltas([absent, None, stream], [0, 1, 0], "stream")
        scaling.check_deltas([window], [0], "window")
        scaling.check_deltas([verified], [0], "verify")
        scaling.check_deltas([dict(window, delta_matched_bytes=500, delta_fallback=1)], [0], "window")
        for sample in (stream, verified, None, dict(window, delta_views=0), dict(window, graph_written=1),
                       dict(window, graph_bytes=100), dict(window, graph_verified=False), dict(window, extra=1),
                       dict(absent, delta_claimed=1), dict(absent, delta_fallback=0)):
            with self.assertRaises(ValueError):
                scaling.check_deltas([sample], [0], "window")
        for samples, steps, mode in (([absent], [1], "window"), ([], [0], "window"), ([], [], "bad"),
                                     ([window], [0], "stream"), ([window], [0], "verify")):
            with self.assertRaises(ValueError):
                scaling.check_deltas(samples, steps, mode)

    def test_query_cache_header_and_index_are_distinct(self):
        fields = scaling.QUERY_VIEW_FIELDS
        empty = dict.fromkeys(fields, 0)
        opened = dict(empty, query_view_bytes=32768, query_view_read=1, query_index_us=11,
                      query_before_private=20, query_mapped_private=28)
        loaded = dict(opened, query_cache_loaded=1)
        retry = dict(empty, query_view_fallback=1)
        scaling.check_mapping([empty, opened, loaded, retry], 4, "read", fields)
        scaling.check_mapping([dict(loaded, query_view_verified=1), retry], 2, "verify", fields)
        for sample, mode in ((opened, "verify"), (opened, "control"), (dict(loaded, query_view_read=0), "read"),
                             (dict(loaded, query_view_fallback=1), "read"), (dict(empty, query_index_us=9), "read"),
                             (dict(empty, query_cache_loaded=1), "read"), (dict(loaded, query_cache_loaded=True), "read")):
            with self.assertRaises(ValueError):
                scaling.check_mapping([sample], 1, mode, fields)

    def test_graph_reads(self):
        empty = dict.fromkeys(scaling.GRAPH_READ_FIELDS, 0)
        decoded = dict(empty, graph_read_bytes=9001, graph_decoded=1, graph_decode_us=52,
                       graph_before_private=8, graph_mapped_private=7)
        direct = dict(decoded, graph_read_only=1)
        verified = dict(direct, graph_read_verified=1)
        retry = dict(decoded, graph_read_fallback=1)
        scaling.check_graph_reads([decoded, empty], 2, "control")
        scaling.check_graph_reads([direct, retry], 2, "read")
        scaling.check_graph_reads([verified, retry], 2, "verify")
        for sample, mode in ((direct, "verify"), (retry, "control"), (decoded, "read"),
                             (verified, "read"), (direct, "control"), (None, "control"),
                             (dict(direct, graph_read_fallback=1), "read"),
                             (dict(empty, graph_decoded=1), "control"),
                             (dict(empty, graph_read_only=False), "control"),
                             (dict(empty, graph_decode_us=2), "control"),
                             (dict(empty, extra=1), "control"), (empty, "bad")):
            with self.assertRaises(ValueError):
                scaling.check_graph_reads([sample], 1, mode)
        with self.assertRaises(ValueError):
            scaling.check_graph_reads([empty], 2, "read")

    def test_parser_counts(self):
        lazy = dict(lazy_attempted=5, lazy_avoided=3, lazy_replayed=2, lazy_verified=0, lazy_steps=256)
        scaling.check_lazy([lazy], 1, "lazy")
        scaling.check_lazy([dict(lazy, lazy_avoided=0, lazy_verified=5)], 1, "lazy-verify")
        for patch in (dict(lazy_avoided=2), dict(lazy_replayed=0), dict(lazy_attempted=False),
                      dict(lazy_steps=257), dict(lazy_verified=5), dict(lazy_replayed=-1)):
            with self.assertRaises(ValueError):
                scaling.check_lazy([dict(lazy, **patch)], 1, "lazy")
        cursor = dict(parser_statements=3, parser_expressions=4, cursor_avoided=9, cursor_verified=0)
        scaling.check_parser([cursor], 1, "cursor")
        scaling.check_parser([dict(cursor, cursor_avoided=0, cursor_verified=7)], 1, "verify")
        for changes in (dict(parser_statements=6), dict(cursor_verified=1), dict(cursor_avoided=11),
                        dict(cursor_avoided=-2), dict(cursor_verified=False), dict(unknown=0)):
            with self.assertRaises(ValueError):
                scaling.check_parser([dict(cursor, **changes)], 1, "cursor")
        for samples, mode in (([cursor], "verify"), (None, "cursor"), ([cursor], "bad"), ([None], "cursor")):
            with self.assertRaises(ValueError):
                scaling.check_parser(samples, 1, mode)

    def test_expansion_counts(self):
        valid = dict(expansion_walks=7, expansion_leaves=3, expansion_saved=0, expansion_checked=3,
                     token_streams=4, token_trees=12, token_checked=4)
        normal = dict(valid, expansion_checked=0, token_checked=0)
        scaling.check_expansion([valid], 1, "verify")
        scaling.check_expansion([normal], 1, "tokens")
        scaling.check_expansion([dict(normal, expansion_saved=3)], 1, "both")
        scaling.check_expansion([dict(normal, expansion_saved=3, token_streams=0, token_trees=0)], 1, "leaves")
        for changes in (dict(expansion_walks=2), dict(expansion_saved=3), dict(expansion_checked=2),
                        dict(token_trees=2), dict(token_checked=0), dict(token_trees=True), dict(extra=0),
                        dict(token_streams=0, token_checked=0), dict(expansion_leaves=-1)):
            with self.assertRaises(ValueError):
                scaling.check_expansion([dict(valid, **changes)], 1, "verify")
        for samples, mode in (([normal], "leaves"), ([valid], "other"), ([], "both"), ([None], "tokens")):
            with self.assertRaises(ValueError):
                scaling.check_expansion(samples, 1, mode)

    def test_owner_counts(self):
        valid = dict(owners_hashed=7, spans_direct=12, spans_fallback=2, hashes_verified=7)
        scaling.check_owners([valid], 1, "verify")
        scaling.check_owners([dict(valid, hashes_verified=0)], 1, "reuse")
        for samples, mode in (([valid], "reuse"), ([valid], "other"), ([], "verify"), ([None], "reuse"),
                              ([dict(valid, hashes_verified=6)], "verify"), ([dict(valid, extra=0)], "verify"),
                              ([dict(valid, spans_direct=-1)], "verify"), ([dict(valid, spans_fallback=True)], "verify"),
                              ([dict(valid, owners_hashed=0, hashes_verified=0)], "verify")):
            with self.assertRaises(ValueError):
                scaling.check_owners(samples, 1, mode)

    def test_trait_candidates(self):
        valid = dict(trait_queries=40, trait_hits=30, trait_nonempty=10, trait_checked=30,
                     trait_indexed=40, trait_symbols=220)
        scaling.check_candidates([valid], 1, "verify")
        scaling.check_candidates([dict(valid, trait_checked=0, trait_indexed=0, trait_symbols=0)], 1, "reuse")
        scaling.check_candidates([dict(valid, trait_checked=0)], 1, "both")
        scaling.check_candidates([dict(valid, trait_hits=0, trait_nonempty=0, trait_checked=0)], 1, "index")
        for samples, mode in (([], "reuse"), ([None], "verify"), ([valid], "reuse"), ([valid], None),
                              ([dict(valid, trait_hits=8)], "verify"), ([dict(valid, trait_queries=5)], "verify"),
                              ([dict(valid, trait_checked=0)], "index"), ([dict(valid, trait_symbols=2049)], "verify"),
                              ([dict(valid, trait_nonempty=-1)], "verify"), ([dict(valid, extra=0)], "verify"),
                              ([dict(valid, trait_nonempty=True)], "verify")):
            with self.assertRaises(ValueError):
                scaling.check_candidates(samples, 1, mode)

    def test_pre_lto_input_counts(self):
        row = dict(checkpoint_steps=[0, 1], object_batches=[{}, {}],
                   bitcode_inputs=[dict(borrowed_bitcode=0), dict(borrowed_bitcode=255)])
        scaling.check_bitcode(row, 2)
        for bad in (None, {}, dict(borrowed_bitcode=True), dict(borrowed_bitcode=-1),
                    dict(borrowed_bitcode=4097), dict(borrowed_bitcode=10, extra=2)):
            with self.assertRaises(ValueError):
                scaling.check_bitcode(dict(row, bitcode_inputs=[row["bitcode_inputs"][0], bad]), 2)
        with self.assertRaises(ValueError):
            scaling.check_bitcode(dict(row, checkpoint_steps=[0, 0]), 2)
        with self.assertRaises(ValueError):
            scaling.check_bitcode(row, 3)
        scaling.check_bitcode(dict(scenario="open", checkpoint_steps=[0],
                                    object_batches=[None], bitcode_inputs=[None]), 1)

    def test_graph_writer_telemetry(self):
        step = "skyforge: measurements checkpoint_step="
        for i in range(3):
            self.assertEqual(scaling.checkpoint_step(step + str(i)), i)
        self.assertEqual(scaling.checkpoint_interval({}), 3)
        for period in (1, 3, 6, 12):
            opts = dict(SKYFORGE_GRAPH_WRITES="checkpoint", SKYFORGE_CHECKPOINT_INTERVAL=str(period))
            self.assertEqual(scaling.checkpoint_interval(opts), period)
            self.assertEqual(scaling.checkpoint_step(step + str(period - 1), period), period - 1)
            with self.assertRaises(ValueError):
                scaling.checkpoint_step(step + str(period), period)
        for bad in ("0", "00", "-1", 6, "600", None):
            with self.assertRaises(ValueError):
                scaling.checkpoint_interval(dict(SKYFORGE_GRAPH_WRITES="checkpoint", SKYFORGE_CHECKPOINT_INTERVAL=bad))
        with self.assertRaises(ValueError):
            scaling.checkpoint_interval(dict(SKYFORGE_CHECKPOINT_INTERVAL="6"))
        for line in ("", step + "3", step + "1\n" + step + "0", step + "-1"):
            with self.assertRaises(ValueError):
                scaling.checkpoint_step(line)
        self.assertIsNone(scaling.graph_counters("skyforge: measurements admission_us=1"))
        self.assertEqual(scaling.launcher({}), scaling.LAUNCHER)
        line = "skyforge: measurements graph_bytes=125 graph_written=80 graph_verified=1"
        self.assertEqual(scaling.graph_counters(line),
                         dict(graph_bytes=125, graph_written=80, graph_verified=1))
        for malformed in (line + "\n" + line, line.replace("80", "126"), line[:-1] + "2",
                          line.replace("80", "-1"), line + "0e-1", line.split(" graph_written=")[0]):
            with self.assertRaises(ValueError):
                scaling.graph_counters(malformed)

    def test_grouping_telemetry(self):
        plan = dict(group_inputs=100, group_count=32, plan_reused=1, plan_bytes=276)
        scaling.check_link_inputs([None, dict(anchors=0, planned=0), dict(anchors=2, planned=3)], [plan] * 3)
        for bad in ([], [dict(anchors=3, planned=2)], [dict(anchors=0, planned=33)]):
            with self.assertRaises(ValueError):
                scaling.check_link_inputs(bad, [plan])
        scaling.check_layouts([None, plan], 2, "keep")
        scaling.check_layouts([{**plan, "plan_reused": 0, "plan_bytes": 0}], 1, "record")
        for layouts, count, mode in (([plan], 1, "record"), ([plan], 2, "keep"),
                                     ([{**plan, "plan_bytes": 275}], 1, "keep"),
                                     ([{**plan, "plan_reused": 2}], 1, "keep"),
                                     ([{**plan, "group_inputs": 32, "plan_bytes": 140}], 1, "keep")):
            with self.assertRaises(ValueError):
                scaling.check_layouts(layouts, count, mode)

    def test_named_layouts(self):
        line = ("skyforge: measurements group_inputs=100 group_count=32 plan_reused=1 plan_bytes=2776\n"
                "skyforge: measurements added_inputs=1 removed_inputs=0 focused_module=0")
        sample = scaling.group_counters(line)
        self.assertEqual(sample["added_inputs"], 1)
        scaling.check_layouts([sample], 1, "adapt")
        aligned = scaling.group_counters(line + "\nskyforge: measurements colocated_inputs=1")
        scaling.check_layouts([aligned], 1, "caller")
        with self.assertRaises(ValueError):
            scaling.check_layouts([aligned], 1, "adapt")
        with self.assertRaises(ValueError):
            scaling.check_layouts([{**aligned, "colocated_inputs": 2}], 1, "caller")
        focused = {**sample, "added_inputs": 0, "focused_module": 1}
        scaling.check_layouts([focused], 1, "focus")
        feedback = scaling.group_counters(line + "\nskyforge: measurements lto_optimize=14 lto_copy=18")
        self.assertEqual((feedback["lto_optimize"], feedback["lto_copy"]), (14, 18))
        scaling.check_layouts([feedback, focused, aligned], 3, "feedback")
        self.assertIsNone(render_scaling.llvm_decisions({"layouts": [feedback, None]}, 2))
        self.assertIsNone(render_scaling.llvm_decisions({"layouts": [feedback]}, 2))
        self.assertEqual(render_scaling.llvm_decisions({"layouts": [feedback, feedback]}, 2),
                         {"lto_optimize": 28, "lto_copy": 36, "focused_module": 0, "colocated_inputs": 0})
        pool = scaling.group_counters(line + "\nskyforge: measurements layout_shared=1"
                                     + "\nskyforge: measurements layout_published=1")
        self.assertEqual((pool["layout_shared"], pool["layout_published"]), (1, 1))
        scaling.check_layouts([pool, feedback], 2, "pool")
        for mode, bad in (("feedback", pool), ("pool", {**pool, "plan_reused": 0, "added_inputs": 0}),
                          ("pool", {**pool, "layout_published": 2})):
            with self.assertRaises(ValueError):
                scaling.check_layouts([bad], 1, mode)
        for mode, bad in (("caller", feedback), ("feedback", {**sample, "lto_copy": 32}),
                          ("feedback", {**feedback, "lto_optimize": 15}),
                          ("feedback", {**feedback, "lto_copy": -1, "lto_optimize": 33})):
            with self.assertRaises(ValueError):
                scaling.check_layouts([bad], 1, mode)
        for mode, bad in (("adapt", focused), ("keep", sample), ("adapt", {**sample, "plan_reused": 0}),
                          ("focus", {**sample, "focused_module": 1}), ("adapt", {**sample, "removed_inputs": 16}),
                          ("adapt", {**sample, "plan_bytes": 276}), ("adapt", {**sample, "removed_inputs": -1})):
            with self.assertRaises(ValueError):
                scaling.check_layouts([bad], 1, mode)
        with self.assertRaises(ValueError):
            scaling.group_counters(line.splitlines()[1])

    def test_experimental_compiler_options(self):
        args = SimpleNamespace(stage_objects="directory", incremental_link=False, prefetch_hir=False,
                               graph_writes=None, object_batch="overlap", isolate_cgu=None, cgu_groups=None,
                               modes=["session"])
        with self.assertRaises(ValueError):
            scaling.experiment(args)
        args.incremental_link = True
        args.graph_writes = "checkpoint"
        with self.assertRaises(ValueError):
            scaling.experiment(args)
        args.stage_objects = "digest"
        self.assertEqual(scaling.experiment(args), dict(SKYFORGE_OBJECT_STAGE="digest",
                                                        SKYFORGE_GRAPH_WRITES="checkpoint",
                                                        SKYFORGE_BATCH_CGU="overlap"))
        args.stage_objects = "journal"
        self.assertEqual(scaling.experiment(args)["SKYFORGE_OBJECT_STAGE"], "journal")
        args.borrow_bitcode = True
        self.assertEqual(scaling.experiment(args)["SKYFORGE_BORROW_BITCODE"], "1")
        args.object_batch = "control"
        with self.assertRaises(ValueError):
            scaling.experiment(args)
        args.borrow_bitcode = False
        args.object_batch = "retain"
        self.assertEqual(scaling.experiment(args)["SKYFORGE_BATCH_CGU"], "retain")
        args.object_batch = "slots"
        args.stage_objects = "digest"
        with self.assertRaises(ValueError):
            scaling.experiment(args)
        args.stage_objects = "journal"
        self.assertEqual(scaling.experiment(args)["SKYFORGE_BATCH_CGU"], "slots")
        args.object_batch = "retain"
        args.stage_objects = "tag"
        args.graph_writes = None
        with self.assertRaises(ValueError):
            scaling.experiment(args)
        args.graph_writes = "checkpoint"
        args.stage_objects = "journal"
        args.object_batch = "fused"
        with self.assertRaises(ValueError):
            scaling.experiment(args)
        args.stage_objects = "digest"
        self.assertEqual(scaling.experiment(args)["SKYFORGE_BATCH_CGU"], "fused")
        args.object_batch = "scratch"
        self.assertEqual(scaling.experiment(args)["SKYFORGE_BATCH_CGU"], "scratch")
        line = "skyforge: measurements batched_cgus=23 batch_cgu_us=17\n"
        scratch = "skyforge: measurements scratch_objects=23"
        self.assertEqual(scaling.object_counters(line + scratch)["scratch_objects"], 23)
        for error in (scratch, line + scratch.replace("23", "24")):
            with self.assertRaises(ValueError):
                scaling.object_counters(error)
        args.object_batch = "retain"
        self.assertEqual(scaling.experiment(args)["SKYFORGE_BATCH_CGU"], "retain")
        kept = "skyforge: measurements retained_objects=22 new_aliases=16 equal_aliases=6"
        args.resume_checkpoint = True
        self.assertEqual(scaling.experiment(args)["SKYFORGE_RESUME_CHECKPOINT"], "1")
        with self.assertRaises(ValueError):
            scaling.experiment(SimpleNamespace(**{**vars(args), "stage_objects": "journal"}))
        args.resume_checkpoint = False
        self.assertEqual(scaling.object_counters(line + kept)["new_aliases"], 16)
        self.assertEqual(scaling.object_counters(line + kept.replace("22", "23"))["retained_objects"], 23)
        for error in (kept, line + kept.replace("22", "24"), line + kept.replace("16", "17"),
                      line + kept + "\n" + scratch):
            with self.assertRaises(ValueError):
                scaling.object_counters(error)
        self.assertFalse(scaling.valid_aliases(dict(retained_objects=0, new_aliases=0,
                                                   equal_aliases=0, batched_cgus=0)))
        self.assertFalse(scaling.valid_aliases(dict(retained_objects=2, new_aliases=1,
                                                   equal_aliases=True, batched_cgus=3)))
        self.assertFalse(scaling.valid_aliases(dict(retained_objects=513, new_aliases=1,
                                                   equal_aliases=0, batched_cgus=514)))
        slots = dict(retained_objects=254, new_aliases=0, equal_aliases=1, batched_cgus=255)
        journal = dict(compared=256, matching=254, refreshed=1, renamed=1)
        scaling.check_slots([slots, None], [journal, None])
        for bad in ([], [None], [dict(journal, compared=1)], [dict(journal, refreshed=2)]):
            with self.assertRaises(ValueError):
                scaling.check_slots([slots], bad)
        args.object_batch = "fused"
        scaling.check_digest_inputs([None, dict(digested=52, generated=2)], 2)
        for case in ([], [dict(digested=1)], [dict(digested=0, generated=0)],
                     [dict(digested=-1, generated=3)], [dict(digested=True, generated=3)]):
            with self.assertRaises(ValueError):
                scaling.check_digest_inputs(case, 1)
        sample = dict(compared=256, matching=254, renamed=1)
        scaling.check_history([None, sample, dict(sample, matching=0, renamed=0)], 3)
        prefix = "skyforge: measurements "
        names = prefix + "compared=256 matching=254 renamed=1"
        private = prefix + "refreshed=1"
        self.assertEqual(scaling.input_history(names + "\n" + private), dict(sample, refreshed=1))
        duplicate = prefix + "refreshed_matches=1"
        self.assertEqual(scaling.input_history("\n".join((names, private, duplicate))),
                         dict(sample, refreshed=1, refreshed_matches=1))
        scaling.check_history([dict(sample, refreshed=2, refreshed_matches=1)], 1)
        for invalid in (dict(sample, refreshed_matches=1), dict(sample, refreshed=1, refreshed_matches=2),
                        dict(sample, matching=0, refreshed=1, refreshed_matches=1)):
            with self.assertRaises(ValueError):
                scaling.check_history([invalid], 1)
        self.assertIsNone(scaling.input_history(""))
        for half in (names, private):
            with self.assertRaises(ValueError):
                scaling.input_history(half)
        for case in ([], [dict(compared=1)], [dict(sample, compared=0)],
                     [dict(sample, refreshed=2)], [dict(sample, refreshed=True)],
                     [dict(sample, renamed=-1)], [dict(sample, matching=True)],
                     [dict(sample, renamed=3)], [dict(sample, renamed=1.0)]):
            with self.assertRaises(ValueError):
                scaling.check_history(case, 1)
        args.stage_objects = "directory"
        args.graph_writes = None
        with self.assertRaises(ValueError):
            scaling.experiment(args)
        args.object_batch = "overlap"
        self.assertEqual(scaling.experiment(args), dict(SKYFORGE_OBJECT_STAGE="1",
                                                        SKYFORGE_BATCH_CGU="overlap"))
        args.stage_objects = "tag"
        self.assertEqual(scaling.experiment(args)["SKYFORGE_OBJECT_STAGE"], "tag")
        for name in ("group", "delta"):
            args.stage_objects = name
            with self.assertRaises(ValueError):
                scaling.experiment(args)
            args.cgu_groups = "pool"
            self.assertEqual(scaling.experiment(args)["SKYFORGE_OBJECT_STAGE"], name)
            args.cgu_groups = None
        args.stage_objects = "tag"
        args.prefetch_hir = True
        args.frontend_jobs = 1
        with self.assertRaises(ValueError):
            scaling.experiment(args)
        args.frontend_jobs = 2
        self.assertEqual(scaling.experiment(args)["SKYFORGE_PREFETCH_HIR"], "1")
        args.isolate_cgu = "one"
        self.assertEqual(scaling.experiment(args)["SKYFORGE_CGU_ISOLATION"], "one")
        args.cgu_groups = "keep"
        with self.assertRaises(ValueError):
            scaling.experiment(args)
        args.isolate_cgu = None
        self.assertEqual(scaling.experiment(args)["SKYFORGE_CGU_GROUPS"], "keep")
        args.modes = ["cargo"]
        with self.assertRaises(ValueError):
            scaling.experiment(args)
        line = "skyforge: measurements batched_cgus=254 batch_cgu_us=92187"
        self.assertEqual(scaling.object_counters(line), dict(batched_cgus=254, batch_cgu_us=92187))
        self.assertIsNone(scaling.object_counters("unbatched"))
        with self.assertRaises(ValueError):
            scaling.object_counters(line + "\n" + line)

    def test_scratch_warning_counts_only_finalized_crate_caches(self):
        with tempfile.TemporaryDirectory() as tmp:
            tree = Path(tmp)
            target = tree / "target/a"
            with self.assertRaises(RuntimeError):
                scaling.workspace_space([tree], ["cargo"], "cargo")
            incr = target / "release/incremental"
            for rel in ["cargo-123/s-1-working", "cargo_util-123/s-2", "cargo-123/s-3"]:
                directory = incr / rel
                directory.mkdir(parents=True)
                (directory / "dep-graph.bin").write_bytes(b"a" * 20)
                (directory / "query-cache.bin").write_bytes(b"b" * 10)
            with patch("scaling.shutil.disk_usage") as usage, redirect_stderr(StringIO()) as log:
                usage.return_value.free = 60
                self.assertEqual(scaling.workspace_space([tree], ["cargo"], "cargo"), [target])
                self.assertEqual(log.getvalue(), "")
                usage.return_value.free = 59
                scaling.workspace_space([tree], ["cargo"], "cargo")
                self.assertIn("incomplete rustc caches", log.getvalue())

    def test_compiler_observations(self):
        work = {"rustc/@file": 2, "rustc/cargo": 1, "rustc/probe": 6, "link": 3}
        sample = dict(scenario="edit", observed_processes=work, observed_cpu_us=work.copy())
        scaling.check_compiler_observations(sample, 3)
        work["rustc/@file"] -= 1
        with self.assertRaises(ValueError):
            scaling.check_compiler_observations(sample, 3)
        work["rustc/@file"] += 1
        work["link"] += 1
        with self.assertRaises(ValueError):
            scaling.check_compiler_observations(sample, 3)
        sample["scenario"] = "open"
        scaling.check_compiler_observations(sample, 3)
        sample["observed_cpu_us"].pop("link")
        with self.assertRaises(ValueError):
            scaling.check_compiler_observations(sample, 3)

    def test_nested_linkers(self):
        parents = {(3, 5): 1, (7, 7): 3, (4, 10): 1, (6, 12): 3}
        samples = {key: (key[1], 2, end) for key, end in zip(parents, (11, 10, 14, 13))}
        self.assertEqual(cpu_profile.link_children(parents, samples), {(7, 7)})
        # Recycled PID, incomplete exit, ambiguous instance and failed read.
        for parent in ((3, 2, 6), (5, 2, 0), (6, 2, 11), None):
            bad = {**samples, (3, 5): parent}
            self.assertEqual(cpu_profile.link_children(parents, bad), set())
        sample = dict(scenario="edit", observed_processes={"rustc/@file": 1, "link": 1, "link/child": 1},
                      observed_cpu_us={"rustc/@file": 400_000, "link": 100_000, "link/child": 700_000})
        scaling.check_compiler_observations(sample, 1)
        self.assertEqual(scaling.wave_metrics(sample)["linker_cpu_s"], 0.8)
        sample["observed_cpu_us"].pop("link/child")
        with self.assertRaises(ValueError):
            scaling.check_compiler_observations(sample, 1)

    def test_retired_allocations_exclude_live_hard_links(self):
        import checkpoint_storage as store
        with tempfile.TemporaryDirectory() as tmp:
            parent = Path(tmp)
            folder = parent / store.INPUTS
            folder.mkdir()
            graph = parent / store.GRAPH
            graph.write_bytes(bytes(36011))
            original = parent / "live.o"
            original.write_bytes(b"a" * 8192)
            os.link(original, folder / "old.o")
            os.link(original, folder / "also.o")
            measured = store.measure([parent])
            self.assertEqual(measured["graph"]["unique_bytes"], 36011)
            self.assertEqual(measured["graph"]["exclusive_bytes"], measured["graph"]["allocated_bytes"])
            self.assertEqual(measured["inputs"]["names"], 2)
            self.assertEqual(measured["inputs"]["logical_bytes"], 16384)
            self.assertEqual(measured["inputs"]["unique_bytes"], 8192)
            self.assertEqual(measured["inputs"]["exclusive_bytes"], 0)
            original.unlink()
            after = store.measure([parent])["inputs"]
            self.assertEqual(after["exclusive_bytes"], measured["inputs"]["allocated_bytes"])
            (folder / "unexpected").mkdir()
            with self.assertRaisesRegex(ValueError, "unexpected checkpoint entry"):
                store.measure([parent])

    def test_retired_file_also_in_object_pool(self):
        import checkpoint_storage as store
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for folder in (store.INPUTS, store.POOL):
                (root / folder).mkdir()
            obj = root / store.POOL / "kept.o"
            obj.write_bytes(b"a" * 4096)
            os.link(obj, root / store.INPUTS / "old.o")
            first = store.measure([root])
            self.assertEqual(first["pool"]["exclusive_bytes"], 0)
            self.assertEqual(first["inputs"]["exclusive_bytes"], 0)
            self.assertEqual(first["combined"]["names"], 2)
            self.assertEqual(first["combined"]["unique_bytes"], 4096)
            self.assertEqual(first["combined"]["exclusive_bytes"], first["pool"]["allocated_bytes"])
            os.link(obj, root / "live.o")
            self.assertEqual(store.measure([root])["combined"]["exclusive_bytes"], 0)

    def test_storage(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            original = root / "object.o"
            original.write_bytes(b"object")
            os.link(original, root / "again.o")
            (root / "copy.o").write_bytes(b"object")
            self.assertEqual(scaling.oss.disk_bytes([root]), dict(logical_bytes=18, unique_bytes=12))

    def test_reuse_across_profiles(self):
        env = {"CARGO_TARGET_DIR": "target/c"}
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            inc = root / "target/c/skyforge-session-split/key/release/incremental"
            other = inc / "cargo-unrelated/s-earlier"
            old = inc / "cargo-measured/s-before"
            for directory in (old, other, inc / "cargo-measured/s-unpublished-working"):
                directory.mkdir(parents=True)
                for name in ("kept.o", "same-bytes.o", "from-other.o"):
                    (directory / name).write_bytes(b"same contents")
            keys = "thin-lto-past-keys.bin"
            (old / keys).write_bytes(b"kept A\nfrom-other B\ngone C\n")
            (other / keys).write_bytes(b"kept A\nfrom-other changed\n")
            prior = scaling.hold_objects(root, env, root)
            self.assertEqual(set(prior), {old, other})
            scaling.retained_checkpoint(root, env, prior)
            probe = scaling.diagnostics("skyforge: measurements checkpoint_step=1", root, env, prior,
                                        compiler_trace=False)
            self.assertNotIn("same_object", probe["counters"])
            with self.assertRaises(RuntimeError):
                scaling.reused_objects(root, env, prior)
            current = inc / "cargo-measured/s-after"
            current.mkdir()
            with self.assertRaises(RuntimeError):
                scaling.retained_checkpoint(root, env, prior)
            os.link(old / "kept.o", current / "kept.o")
            os.link(other / "from-other.o", current / "from-other.o")
            (current / "same-bytes.o").write_bytes(b"same contents")
            (current / "input.bc").write_bytes(b"code")
            (current / keys).write_bytes(b"kept A\nfrom-other changed\nnew C\n")
            for path in old.iterdir():
                path.unlink()
            old.rmdir()
            self.assertEqual(scaling.reused_objects(root, env, prior),
                             dict(objects=3, same_object=1, common_names=3, bitcode_files=1,
                                  lto_keys=3, common_lto_modules=2, same_lto_key=1))
            ambiguous = {**prior, inc / "cargo-measured/s-older": prior[old]}
            self.assertNotIn("same_lto_key", scaling.reused_objects(root, env, ambiguous))
            (current / keys).unlink()
            self.assertNotIn("lto_keys", scaling.reused_objects(root, env, prior))
            with self.assertRaisesRegex(RuntimeError, "missing warm objects"):
                scaling.reused_objects(root, env, {other: prior[other]})
            (inc / "cargo-unrelated/s-extra").mkdir()
            with self.assertRaisesRegex(RuntimeError, "saw 2"):
                scaling.reused_objects(root, env, prior)

    def test_malformed_lto_keys(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for data in (b"a 1\na 2\n", b"a\n", b"a b c", b" b", b"a ", b"x" * 1048577):
                (root / "thin-lto-past-keys.bin").write_bytes(data)
                with self.assertRaises(RuntimeError):
                    scaling.thin_lto_keys(root)

    def test_link_evidence(self):
        def decision(line):
            result = scaling.diagnostics(
                "skyforge: msvc stable_objects=256\n" + line, None, None, None, compiler_trace=False)
            counters = result["counters"]
            return counters["link_update"], counters["full_link"]

        self.assertEqual(decision(""), (0, 0))
        self.assertEqual(decision("2 modules have changed"), (1, 0))
        self.assertEqual(decision("2 modules have changed\nPerforming full link"), (0, 1))
        log = ("skyforge: msvc stable_objects=256\nwarning: LINK : Removed file: old.o\n"
               "LINK : New file: new.o\nLINK : object file added; performing full link")
        counts = scaling.diagnostics(log, None, None, None, compiler_trace=False)["counters"]
        self.assertEqual([counts[k] for k in ("link_added_files", "link_removed_files",
                                              "link_added_fallback", "full_link", "link_update")],
                         [1, 1, 1, 1, 0])

    def test_wave_counters(self):
        metrics = scaling.wave_metrics(dict(
            wall_us=1_250_000, tree_cpu_us=5_000_000, sampled_peak_private_bytes=2**31, max_sample_gap_us=2_750,
            observed_cpu_us={"rustc/@file": 2_500_000, "rustc/probe": 100_000,
                             "link": 200_000, "rust-lld": 700_000,
                             "skyforge-cargo": 1_300_000, "other": 200_000}))
        self.assertEqual(metrics, dict(wall_s=1.25, cpu_s=5, peak_private_gib=2, sample_gap_ms=2.75,
                                       compiler_cpu_s=2.6, linker_cpu_s=0.9, cargo_cpu_s=1.3))
        resident = scaling.wave_metrics(dict(sampled_peak_private_ws_bytes=2**30, retained_private_ws_bytes=3*2**20))
        self.assertEqual(resident, dict(peak_private_ws_gib=1, retained_private_ws_mib=3))

    def test_disk_timeline(self):
        from disk_profile import drive_name, paths, peaks
        from session_bench import Meter
        self.assertEqual(drive_name(["c:", "C:"]), "C:")
        self.assertEqual(paths("C:")["write_s"], r"\LogicalDisk(C:)\Avg. Disk sec/Write")
        for drives in ([], [""], ["C:", "D:"], ["//share"], ["C:extra"]):
            with self.assertRaises(ValueError):
                drive_name(drives)
        with self.assertRaises(ValueError):
            Meter(disk_sample=object())
        usage = dict(tree_cpu_us=0, kernel_cpu_us=0, read_bytes=0, write_bytes=0, page_faults=0)
        cpu = SimpleNamespace(idle=3)
        profiler = SimpleNamespace(psutil=SimpleNamespace(cpu_times=lambda: cpu, disk_io_counters=lambda: None,
                                                          virtual_memory=lambda: SimpleNamespace(available=5)))
        with patch("session_bench.parallel.accounting", return_value=(lambda: usage, lambda: (3, 2, 1))):
            sample = unittest.mock.Mock(return_value={"queue": 2})
            meter = Meter(profiler, timeline=True, disk_sample=sample)
        meter.previous = None
        meter.area = meter.peak = [0, 0, 0]
        meter.last_sample_ns = meter.longest_gap_ns = meter.sample_count = meter.next_ns = meter.origin_ns = 0
        meter.series, meter.start_usage, meter.host_start = [], usage, cpu
        with patch("session_bench.perf_counter_ns", side_effect=[0, 100_000_000, 250_000_000]):
            for _ in range(3):
                meter.record_sample()
        self.assertEqual(len(meter.series), 2)
        self.assertNotIn("disk", meter.series[0])
        self.assertEqual(meter.series[1]["disk"], {"queue": 2})
        sample.assert_called_once_with()
        self.assertEqual(peaks(meter.series[:1]), {})
        with self.assertRaises(ValueError):
            peaks(meter.series)
        values = dict.fromkeys(paths("X:"), 0)
        values.update(write_s=0.002, sample_us=250, host_modified_bytes=2**20)
        meter.series[1]["disk"] = values
        self.assertEqual(scaling.wave_metrics({"timeline": meter.series})["drive_max_avg_write_ms"], 2)
        self.assertEqual(peaks(meter.series)["host_max_modified_mib"], 1)
        for value in (float("nan"), -1, True):
            values["avg_queue"] = value
            with self.assertRaises(ValueError):
                peaks(meter.series)

    def test_memory_integral(self):
        from session_bench import Meter
        meter = Meter.__new__(Meter)
        meter.previous = None
        meter.area = [0, 0, 0]
        meter.last_sample_ns = meter.longest_gap_ns = meter.sample_count = 0
        meter.timeline = False
        meter.peak = [0, 0, 0]
        meter.sample = iter([(100, 60, 10), (200, 80, 20), (0, 20, 0)]).__next__
        meter.commit = {}
        with patch("session_bench.perf_counter_ns", side_effect=[1_000_000_000, 3_000_000_000, 4_000_000_000]):
            for rustc, link in [(100, 0), (30, 170), (0, 0)]:
                meter.commit.update(rustc=rustc, link=link)
                meter.record_sample()
        self.assertEqual(meter.at_peak, {"rustc": 30, "link": 170})
        self.assertEqual(meter.area, [v * 2_000_000_000 for v in (500, 250, 50)])
        row = dict(sampled_peak_private_bytes=200, sampled_peak_ws_bytes=80, sampled_peak_private_ws_bytes=20,
                   memory_window_us=4_000_000, private_byte_seconds=500, ws_byte_seconds=250,
                   private_ws_byte_seconds=50)
        self.assertEqual(scaling.wave_metrics(row)["private_gib_seconds"], 500 / 2**30)
        for incorrect in (dict(memory_window_us=0), dict(private_byte_seconds=801),
                          dict(private_ws_byte_seconds=60, ws_byte_seconds=40)):
            with self.assertRaises(ValueError):
                scaling.wave_metrics({**row, **incorrect})

    @unittest.skipUnless(os.name == "nt", "Windows Job accounting")
    def test_resident_memory(self):
        import subprocess
        import sys
        # Job membership lasts until exit, so sample in a disposable parent.
        probe = """
import json, subprocess, sys
from session_bench import Meter
m = Meter(attribute_commit=True)
with subprocess.Popen([sys.executable, "-c", "data=bytearray(8388608);print(1,flush=True);input()"],
                      stdin=subprocess.PIPE, stdout=subprocess.PIPE) as child:
    try:
        if child.stdout.readline().strip() != b"1":
            raise RuntimeError("memory probe did not start")
        m.start()
        print(json.dumps(m.finish()))
    finally:
        child.communicate(b"q\\n", timeout=10)
"""
        data = json.loads(subprocess.check_output([sys.executable, "-c", probe], timeout=30,
                                                  cwd=Path(__file__).parent, text=True))
        self.assertEqual(sum(data["commit_at_peak_bytes"].values()), data["sampled_peak_private_bytes"])
        self.assertEqual(sum(data["retained_commit_bytes"].values()), data["retained_private_bytes"])
        self.assertGreater(data["retained_ws_bytes"], 0)
        self.assertGreater(data["memory_window_us"], 0)
        self.assertGreater(scaling.wave_metrics(data)["working_set_gib_seconds"], 0)
        self.assertGreaterEqual(data["sampled_peak_ws_bytes"], data["retained_ws_bytes"])
        if "sampled_peak_private_ws_bytes" in data:
            self.assertGreater(data["retained_private_ws_bytes"], 0)
            self.assertLessEqual(data["sampled_peak_private_ws_bytes"], data["sampled_peak_ws_bytes"])
            self.assertLessEqual(data["retained_private_ws_bytes"], data["sampled_peak_private_ws_bytes"])
        else:
            self.assertNotIn("retained_private_ws_bytes", data)

    def test_phase_limits(self):
        sample = dict(limited_phase=2, phase_wait_us=45, phase_hold_us=104)
        scaling.check_limits([sample], [149], "analysis")
        for observations, elapsed, phase in [([sample], 200, "expansion"), ([sample], 200, "unknown"),
                                             ([sample], 148, "analysis"), ([None], 500, "analysis"),
                                             ([], 999, "analysis"), ([dict(sample, phase_wait_us=-1)], 200, "analysis"),
                                             ([dict(sample, phase_hold_us=0)], 200, "analysis")]:
            with self.assertRaises(ValueError):
                scaling.check_limits(observations, [elapsed], phase)

    def test_resolver_measurements(self):
        row = dict(detached_slots=3, indexed_slots=4)
        scaling.check_resolvers([row], 1)
        for samples in ([], [None], [dict(row, indexed_slots=3)], [dict(row, detached_slots=-1)],
                        [dict(row, indexed_slots=True)], [dict(detached_slots=1)]):
            with self.assertRaises(ValueError):
                scaling.check_resolvers(samples, 1)

    def test_metadata_measurements(self):
        row = dict(mapped_rlibs=5, verified_rlibs=5, fallback_rlibs=1, archive_bytes=2048, section_bytes=800)
        line = "skyforge: measurements " + " ".join(f"{k}={v}" for k, v in row.items())
        self.assertEqual(scaling.measurement(line, *scaling.VIEW_FIELDS), row)
        scaling.check_views([row], 1, "verify")
        read = dict(row, verified_rlibs=0)
        scaling.check_views([read], 1, "read")
        counts = dict(view_hits=2, view_misses=3, view_hit_bytes=512)
        extra = "skyforge: measurements view_hits=2 view_misses=3 view_hit_bytes=512"
        self.assertEqual(scaling.metadata_counters(line + "\n" + extra), {**row, **counts})
        scaling.check_views([{**row, **counts}], 1, "check-reuse")
        scaling.check_views([{**read, **counts}], 1, "reuse")
        for invalid in (dict(view_hits=1), dict(view_hit_bytes=0), dict(view_misses=-1),
                        dict(view_hit_bytes=4096), dict(view_misses=0, view_hits=5)):
            with self.assertRaises(ValueError):
                scaling.check_views([{**read, **counts, **invalid}], 1, "reuse")
        with self.assertRaises(ValueError):
            scaling.metadata_counters(extra)
        for views, mode in [([row], "read"), ([read], "verify"), ([row], "unknown"), ([], "verify"),
                            ([None], "verify"), ([dict(row, verified_rlibs=4)], "verify"),
                            ([dict(row, fallback_rlibs=-1)], "verify"), ([dict(row, archive_bytes=1)], "verify"),
                            ([dict(row, section_bytes=0)], "verify"), ([dict(row, verified_rlibs=True)], "verify")]:
            with self.assertRaises(ValueError):
                scaling.check_views(views, 1, mode)

    def test_compiler_phases(self):
        import phase_costs
        text = ""
        for i, mark in enumerate(phase_costs.MARKS):
            text += (f"skyforge: phase {mark} us={i*4000} user={i*2000} kernel={i*3000} thread=7 "
                     f"core=2 local_user={i*1000} local_kernel={i*2000} private=2097152 resident=4096 faults={i}\n")
        p = phase_costs.parse(text)
        wave = dict(compiler_phases=[p, p])
        first = next(phase_costs.intervals([wave, wave]))
        self.assertEqual(first, dict(start="parsed", end="expanded", compiler_wall_s=0.004,
                                     cpu_s=0.01, kernel_s=0.006, caller_s=0.006,
                                     total_cpu_s=0.02, total_kernel_s=0.012, total_caller_s=0.012,
                                     end_private_mib=2, faults=2))
        p["expanded"]["thread"] += 1
        switched = next(phase_costs.intervals([wave]))
        self.assertIsNone(switched["caller_s"])
        self.assertIsNone(switched["total_caller_s"])
        self.assertEqual(switched["total_cpu_s"], 0.01)
        for broken in ("", text + text, text.replace("us=8000 ", "us=1 "),
                       text.replace("kernel=3000 ", "kernel=-1 "), text.replace("expanded", "report")):
            with self.assertRaises(ValueError):
                phase_costs.parse(broken)
        with self.assertRaises(ValueError):
            phase_costs.check([p], 2)

    def test_thinlto_tasks(self):
        import phase_costs as ph
        tasks = ph.parse_tasks(
            "skyforge: task select thread=7 units=8 start=0 end=1000 user=200 kernel=100\n"
            "skyforge: task optimize thread=8 units=1 start=1000 end=3000 user=1000 kernel=0\n"
            "skyforge: task materialize thread=7 units=4 start=1000 end=2000 user=300 kernel=200\n"
            "skyforge: task materialize thread=8 units=3 start=3000 end=5000 user=300 kernel=400\n")
        marks = dict(parsed=dict(us=0), joined=dict(us=5000))
        row = dict(compiler_phases=[marks, marks], backend_tasks=[tasks, tasks],
                   object_batches=[dict(batched_cgus=7)] * 2)
        ph.check_tasks(row)
        self.assertEqual(list(ph.backend([row, row]))[-1],
                         dict(kind="materialize", units=7, compiler_span_s=0.004, caller_s=0.0024,
                              kernel_s=0.0012, total_units=28, total_caller_s=0.0048, total_kernel_s=0.0024))
        for bad in ([], tasks[:-1], [*tasks, tasks[0]], [*tasks[:-1], dict(tasks[-1], start=2000)],
                    [dict(tasks[0], units=10), *tasks[1:]], [*tasks[:-1], dict(tasks[-1], end=5001)]):
            with self.assertRaises(ValueError):
                ph.check_tasks(dict(row, backend_tasks=[tasks, bad]))
        with self.assertRaises(ValueError):
            ph.parse_tasks("skyforge: task optimize unknown")

    def test_process_windows(self):
        row = dict(process_spans_us=[
            ("link", 800000, 900000, 50000), ("rustc/probe", 1, 20, 0),
            ("rustc/___", 200000, 410000, 4000),
            ("rustc/@file", 500000, 950000, 400000)])
        self.assertEqual(render_scaling.process_windows(row, 1), [[(0.5, 0.95)], [(0.8, 0.9)]])
        self.assertIsNone(render_scaling.process_windows(row, 2))
        row["process_spans_us"][0] = ("link", 900000, 800000, 50000)
        self.assertIsNone(render_scaling.process_windows(row, 1))

    def test_process_cpu_is_per_request(self):
        # Emulate nonzero worker lifetime counters before the next request.
        events = {f"{name}_{stage}_us": 123456 + i * step
                  for name, step in (("user", 7), ("kernel", 11))
                  for i, stage in enumerate(scaling.CPU_MARKS)}
        row = dict(durations_us=[1000, 2000], diagnostics=[dict(counters=events)] * 2)
        self.assertEqual(scaling.compiler_cpu(row), dict.fromkeys(scaling.CPU_MARKS[1:], 36))
        events["user_analyzed_us"] = 1
        with self.assertRaises(ValueError):
            scaling.compiler_cpu(row)
        del events["user_analyzed_us"]
        self.assertIsNone(scaling.compiler_cpu(row))

    def test_published_matrix(self):
        path = BASE / "scale-3.jsonl"
        summary = list(scaling.summaries(path))
        self.assertEqual(len(summary), 9)
        row, = (r for r in summary if r["mode"] == "sccache" and r["scenario"] == "edit")
        self.assertEqual(row["requests_not_cacheable"], 18)
        self.assertEqual(row["cache_hits"], 0)
        samples = [r for r in list(map(json.loads, path.read_text("utf-8").splitlines()))[1:]
                   if r["mode"] == "sccache" and r["scenario"] == "edit"]
        self.assertEqual(row["total_wall_s"], round(sum(r["wall_us"] for r in samples) / 1e6, 4))
        self.assertEqual(row["total_cpu_s"], round(sum(r["tree_cpu_us"] for r in samples) / 1e6, 4))
        self.assertEqual(row["max_peak_private_gib"],
                         round(max(r["sampled_peak_private_bytes"] for r in samples) / 2**30, 4))
        self.assertIn("--no-run", render_scaling.render([path]))
        with self.assertRaises(ValueError):
            render_scaling.render([path, path])

    def test_job_peak_and_observation_gaps(self):
        path = BASE / "tuning/delta256-wide10.jsonl"
        _, *rows = map(json.loads, path.read_text("utf-8").splitlines())
        for stats in scaling.summaries(path):
            arm = [r for r in rows if r["mode"] == stats["mode"]]
            waves = [r for r in arm if r["scenario"] == stats["scenario"]]
            self.assertEqual(stats["arm_peak_commit_gib"],
                             round(max(r["job_peak_commit_bytes"] for r in arm) / 2**30, 4))
            self.assertEqual(stats["max_sample_gap_ms"],
                             round(max(r["max_sample_gap_us"] for r in waves) / 1000, 4))

    def test_experimental_reports(self):
        control = BASE / "warm-3.jsonl"
        isolated = BASE / "tuning/unit64-matched.jsonl"
        feedback = BASE / "tuning/feedback64-wide3.jsonl"
        opts, waves, _ = render_scaling.compact(feedback)
        self.assertEqual(opts["study"], "feedback64")
        decisions, = (row["llvm"] for row in waves if "llvm" in row and row["scenario"] == "edit")
        self.assertEqual([d["lto_copy"] for d in decisions], [96] + [186] * 5)
        self.assertEqual([d["focused_module"] for d in decisions], [3] + [0] * 5)
        config, rows, _ = render_scaling.compact(isolated)
        self.assertEqual(config["study"], "function64")
        self.assertEqual(set(row["linkage"] for row in rows), {"compact"})
        with self.assertRaises(ValueError):
            render_scaling.render([control, isolated])
        delta = BASE / "tuning/delta256-wide3.jsonl"
        checkpoint = BASE / "tuning/checkpoint256-wide3.jsonl"
        self.assertEqual(render_scaling.compact(delta)[0]["study"], "delta")
        opts, waves, _ = render_scaling.compact(checkpoint)
        self.assertEqual(opts["study"], "checkpoint")
        for row in waves:
            if row["scenario"] == "open":
                self.assertEqual(len(row["processes"][0][0]), 3)
                self.assertTrue(row["resources"][0])
                self.assertEqual(row["low_cpu"], [[]])
        self.assertEqual([row["deferred_saves"] for row in waves if row["mode"] == "session"
                          and row["scenario"] == "edit"], [12])
        with tempfile.TemporaryDirectory() as tmp:
            malformed = Path(tmp) / "invalid.jsonl"
            head, *rows = map(json.loads, checkpoint.read_text("utf-8").splitlines())
            edit = next(row for row in rows if row["mode"] == "session" and row["scenario"] == "edit")
            for broken in ([0, 1, 3], [0, 1], [0, True, 2]):
                edit["checkpoint_steps"] = broken
                malformed.write_text("\n".join(map(json.dumps, [head, *rows])), "utf-8")
                with self.assertRaises(ValueError):
                    render_scaling.compact(malformed)
            path = Path(tmp) / "module.jsonl"
            head, *rows = map(json.loads, control.read_text("utf-8").splitlines())
            head.update(edit_pattern="module", session_options={"SKYFORGE_CGU_GROUPS": "caller"})
            for row in rows:
                if row["scenario"] == "edit":
                    row["edited_sites"] = [rotating.SITES[rotating.site(i, row["trial"])] for i in range(3)]
                if row["mode"] == "session" and row["scenario"] != "unchanged":
                    row["layouts"] = [None] * 3
            path.write_text("\n".join(map(json.dumps, [head, *rows])), "utf-8")
            self.assertEqual(render_scaling.compact(path)[0]["study"], "module")
            with self.assertRaises(ValueError):
                render_scaling.render([control, path])
            pool = path.with_name("pool.jsonl")
            meta = dict(head, session_options={"SKYFORGE_CGU_GROUPS": "pool"})
            pool.write_text("\n".join(map(json.dumps, [meta, *rows])), "utf-8")
            self.assertEqual(render_scaling.compact(pool)[0]["study"], "pool")
            report = render_scaling.render([isolated, path, control, feedback, pool], collection=True)
            for key in ("local", "module", "pool", "function64", "feedback64"):
                self.assertIn(f'"study":"{key}"', report)
            self.assertIn('id="repeats"', report)
            with self.assertRaises(ValueError):
                render_scaling.render([control, isolated, isolated], collection=True)
            head["logical_cpus"] += 1
            path.write_text("\n".join(map(json.dumps, [head, *rows])), "utf-8")
            with self.assertRaises(ValueError):
                render_scaling.render([control, path], collection=True)

    def test_canonical_study_commands(self):
        cases = ("local", "checkpoint", "module", "mixed", "pool", "delta", "feedback", "function64",
                 "feedback64", "retained", "rotation", "slots")
        examples = [(name, False, None) for name in cases] + [
            ("checkpoint", True, None), ("slots", False, "cargo"), ("retained", False, "sccache")]
        for study, digest, control in examples:
            with self.subTest(study=study, digest=digest, control=control), tempfile.TemporaryDirectory() as tmp:
                args = SimpleNamespace(study=study, project="cargo", root=Path(tmp), batch=1,
                                       widths=[3, 5], rounds=6, first_edit=100, prepared=False,
                                       incremental_link=digest, timeline=True, disk_profile=study == "rotation",
                                       worktrees_root=None, control=control)
                with (patch.object(bench_warm, "sys", SimpleNamespace(platform="win32", executable="python",
                                                                     stderr=StringIO())),
                      patch.dict("sys.modules", {"psutil": object()}),
                      patch("bench_warm.shutil.which", return_value=None if control == "cargo" else "sccache"),
                      patch("bench_warm.subprocess.run") as run, patch("bench_warm.render", return_value="ok"),
                      patch("scaling.summaries", return_value=()), patch("scaling.launcher"),
                      patch.object(Path, "is_file", return_value=True)):
                    bench_warm.bench(args)
                steps = [call.args[0][3:] for call in run.call_args_list]
                prime = [s for s in steps if s[0] == "prime"]
                timed = [s for s in steps if s[0] == "run"]
                pool = study in ("pool", "delta", "slots")
                leased = study in ("retained", "rotation", "slots")
                if control:
                    for s in [*timed, steps[-1]]:
                        self.assertEqual(s[s.index("--modes") + 1:][:2], [control, "session"])
                    self.assertNotIn("sccache" if control == "cargo" else "cargo",
                                     [word for step in prime for word in step])
                self.assertEqual(len(prime), 4 if pool else 1 if study == "local" else 2)
                if pool:
                    controls, donor, peers, again = prime
                    self.assertEqual(controls[controls.index("--modes") + 1:][:2],
                                     [control, "--root"] if control else ["cargo", "sccache"])
                    self.assertEqual(donor[donor.index("--count") + 1], "1")
                    self.assertEqual(donor[donor.index("--modes") + 1], "session")
                    self.assertEqual(peers[peers.index("--count") + 1], "3")
                    self.assertEqual(peers[peers.index("--modes") + 1], "session")
                    self.assertEqual(peers[peers.index("--start") + 1], "1")
                    self.assertEqual(again[again.index("--count") + 1], "5")
                    self.assertEqual("--modes" in again, bool(control))
                    self.assertNotIn("--start", again)
                self.assertEqual([s[s.index("--first-edit") + 1] for s in timed], ["100", "107"])
                self.assertEqual("--checkpoints" in steps[-1], study == "rotation")
                for s in prime + timed:
                    self.assertEqual("--disk-profile" in s, study == "rotation" and s[0] == "run")
                    self.assertEqual("--codegen-units" in s, study in ("function64", "feedback64"))
                    self.assertEqual("--timeline" in s, s[0] == "run")
                    donor = pool and s[0] == "prime" and s[s.index("--count") + 1] == "1"
                    self.assertEqual("--stage-objects" in s, (study == "delta" or digest or leased) and s[0] == "run")
                    if "--stage-objects" in s:
                        stage = {"slots": "journal", "delta": "delta"}.get(study, "digest")
                        self.assertEqual(s[s.index("--stage-objects") + 1], stage)
                    self.assertEqual("--incremental-link" in s,
                                     digest or study in ("retained", "rotation") or (study in ("delta", "slots") and s != prime[0]))
                    self.assertEqual("--cgu-groups" in s,
                                     donor or (s[0] == "run" and study not in ("local", "checkpoint", "function64", "retained", "rotation")))
                    for flag in ("--graph-read", "--query-view", "--sysroot-view", "--recycle-inputs",
                                 "--stream-driver", "--batch-driver"):
                        self.assertEqual(flag in s, study == "rotation" and s[0] == "run")
                    checkpoint = (study == "checkpoint" or leased) and s[0] == "run"
                    self.assertEqual("--graph-writes" in s, checkpoint)
                    self.assertEqual("--object-batch" in s, checkpoint)
                    for flag in ("--borrow-bitcode", "--checkpoint-interval", "--phase-profile", "--metadata-view",
                                 "--compact-resolver", "--release-graph"):
                        self.assertEqual(flag in s, leased and s[0] == "run")
                    if "--borrow-bitcode" in s:
                        self.assertEqual(s[s.index("--checkpoint-interval") + 1], "6")
                        self.assertEqual(s[s.index("--metadata-view") + 1], "read")
                    if "--graph-writes" in s:
                        self.assertEqual(s[s.index("--graph-writes") + 1], "checkpoint")
                        batch = {"slots": "slots", "retained": "retain", "rotation": "retain"}.get(
                            study, "fused" if digest else "overlap")
                        self.assertEqual(s[s.index("--object-batch") + 1], batch)
                    if "--cgu-groups" in s:
                        self.assertEqual(s[s.index("--cgu-groups") + 1], "pool" if pool else "feedback")
                    self.assertEqual("--edit-pattern" in s, s[0] == "run" and (pool or study in ("module", "mixed")))
                    if "--edit-pattern" in s:
                        self.assertEqual(s[s.index("--edit-pattern") + 1], "module" if pool else study)
                    self.assertEqual("--isolate-cgu" in s, s[0] == "run" and study == "function64")

    def test_low_cpu_intervals(self):
        find = render_scaling.low_cpu_intervals
        self.assertEqual(find(None), [])
        # Exactly half a CPU ends an interval. The next qualifying span
        # runs through the last sample and must be counted as well.
        points = [[i * 500_000, cpu] for i, cpu in enumerate(
            (0, 100_000, 200_000, 300_000, 400_000, 650_000, 650_000, 650_000, 650_000, 650_000))]
        self.assertEqual(find(points), [[0, 2_000_000, 400_000], [2_500_000, 4_500_000, 0]])
        self.assertEqual(find(points[1:-1]), [])
        self.assertEqual(find(points[:2] + points[3:7] + points[8:]), [])
        self.assertEqual(find([[0, 0], [10_000_000, 0]]), [])

    def test_resource_timeline(self):
        point = dict(us=466, tree_cpu_us=0, private_bytes=80, ws_bytes=50)
        later = dict(us=262983, tree_cpu_us=3156250, private_bytes=140, ws_bytes=90)
        self.assertIsNone(render_scaling.resource_points({}))
        self.assertIsNone(render_scaling.resource_points({"timeline": [point]}))
        self.assertEqual(render_scaling.resource_points({"timeline": [point, later]}),
                         [[466, 0, 80, 50], [262983, 3156250, 140, 90]])
        for bad in (later, dict(later, us=263002, tree_cpu_us=10),
                    dict(later, us=263002, private_bytes=-1)):
            with self.assertRaises(ValueError):
                render_scaling.resource_points({"timeline": [point, later, bad]})

    def test_checkpoint_rotation_detail(self):
        path = BASE / "tuning/guard-reuse-a10.jsonl"
        header, *rows = map(json.loads, path.read_bytes().splitlines())
        deferred, _, saved = (render_scaling.compiler_detail(r) for r in rows if r["scenario"] == "edit")
        self.assertEqual((deferred["bitcode"], deferred["recycled_bitcode"]), (2550, 0))
        self.assertEqual((saved["bitcode"], saved["recycled_bitcode"]), (0, 2550))
        self.assertEqual((saved["recycled_objects"], saved["recycle_moved"]), (2540, 60))
        self.assertEqual((saved["copies"], saved["copy_bytes"], saved["links"]), (0, 0, 10))
        self.assertEqual(saved["hash_bytes"], 146444550)
        # The pilot used a different interval and detailed wait counters.
        # Only the canonical options qualify for the named comparison.
        for key, value in (("SKYFORGE_CHECKPOINT_INTERVAL", "6"), ("SKYFORGE_INPUT_IO", "1")):
            with self.assertRaises(ValueError):
                render_scaling.comparison_settings(header, path)
            header["session_options"][key] = value
        self.assertEqual(render_scaling.comparison_settings(header, path), ("rotation", False, "force"))
        del header["session_options"]["SKYFORGE_RECYCLE_INPUTS"]
        with self.assertRaises(ValueError):
            render_scaling.comparison_settings(header, path)

    def test_linker_comparisons(self):
        compact = BASE / "warm-3.jsonl"
        incremental = BASE / "ilk-3.jsonl"
        report = render_scaling.render([compact, incremental])
        for kind in ["compact", "incremental"]:
            self.assertIn(f'"linkage":"{kind}"', report)
        self.assertIn('id="goal"', report)
        self.assertIn("CPU budget for this wave", report)
        self.assertIn("Compiler CPU is included in job CPU", report)
        with self.assertRaises(ValueError):
            render_scaling.render([compact, incremental, BASE / "warm-5.jsonl"])
        for case in ("mixed profile", "unexpected setting", "unexpected edits",
                     "missing database", "empty database"):
            with self.subTest(case=case), tempfile.TemporaryDirectory() as tmp:
                header, *rows = map(json.loads, incremental.read_text("utf-8").splitlines())
                row = next(r for r in rows if r["mode"] == "session" and r["scenario"] == "edit")
                if case == "mixed profile":
                    header["lto_off"] = True
                elif case == "unexpected setting":
                    header["session_options"]["SKYFORGE_JOBS"] = "1"
                elif case == "unexpected edits":
                    header["edit_pattern"] = "reshape"
                    for sample in rows:
                        if sample["scenario"] == "edit":
                            sample["edited_sites"] = [
                                rotating.SITES[rotating.site(i, sample["trial"])] for i in range(header["agents"])]
                elif case == "missing database":
                    del row["ilk_bytes"]
                elif case == "empty database":
                    row["ilk_bytes"][0] = 0
                path = Path(tmp) / "sample.jsonl"
                path.write_text("\n".join(map(json.dumps, [header, *rows])), encoding="utf-8")
                with self.assertRaises(ValueError):
                    render_scaling.render([compact, path])

    def test_rejects_invalid_comparisons(self):
        data = list(map(json.loads, (BASE / "scale-3.jsonl").read_text("utf-8").splitlines()))
        for case in ("missing", "duplicate", "ran tests", "no compile", "bad clock",
                     "failed tests", "stale", "lost graph", "missing counter", "wrong site",
                     "unrecorded sites", "missing placements", "wrong placement", "wrong module tree",
                     "unexpected module tree"):
            with self.subTest(case=case), tempfile.TemporaryDirectory() as temp:
                rows = copy.deepcopy(data)
                edit = next(r for r in rows[1:] if r["mode"] == "session" and r["scenario"] == "edit")
                if case == "missing":
                    rows.pop()
                elif case == "duplicate":
                    rows.append(edit)
                elif case == "ran tests":
                    edit["events_us"][0]["harness"] = 42
                elif case == "no compile":
                    del edit["events_us"][0]["compile"]
                elif case == "bad clock":
                    edit["start_offsets_us"][0] = edit["wall_us"]
                elif case == "failed tests":
                    for row in rows[1:]:
                        if row["full"]:
                            row["tests_passed"] = 0
                elif case == "stale":
                    edit["tests_sha256"] = "different"
                elif case == "lost graph":
                    edit["session"][0]["graph_hit"] = 0
                elif case == "missing counter":
                    del edit["tree_cpu_us"]
                elif case == "wrong site":
                    edit["edited_sites"] = ["url"] * 3
                elif case == "unrecorded sites":
                    rows[0]["edit_pattern"] = "rotate"
                elif case == "unexpected module tree":
                    edit["module_tree"] = 0
                elif case == "wrong module tree":
                    rows[0]["edit_pattern"] = "mixed"
                    for sample in rows[1:]:
                        if sample["scenario"] == "edit":
                            sample["edited_sites"] = [
                                rotating.SITES[rotating.site(i, sample["trial"])] for i in range(3)]
                            sample["module_tree"] = rotating.module_tree(3, sample["trial"])
                    edit["module_tree"] = (edit["module_tree"] + 1) % 3
                elif case == "missing placements":
                    rows[0]["session_options"]["SKYFORGE_CGU_ISOLATION"] = "one"
                elif case == "wrong placement":
                    rows[0]["session_options"]["SKYFORGE_CGU_ISOLATION"] = "control"
                    for sample in rows[1:]:
                        if sample["mode"] == "session" and sample["scenario"] != "unchanged":
                            sample["isolations"] = [None] * 3
                    edit["isolations"][0] = dict(isolated_cgu=1, retained_cgu=1, inline_copies=3)
                path = Path(temp) / "samples.jsonl"
                path.write_text("\n".join(map(json.dumps, rows)), encoding="utf-8")
                with self.assertRaises(ValueError):
                    list(scaling.summaries(path))


if __name__ == "__main__":
    unittest.main()
