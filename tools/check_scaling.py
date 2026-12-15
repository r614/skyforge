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

import render_scaling
import scaling


BASE = Path(__file__).resolve().parents[1] / "docs/results/windows"


class Scaling(unittest.TestCase):
    def test_graph_writer_telemetry(self):
        self.assertIsNone(scaling.graph_counters("skyforge: measurements admission_us=1"))
        self.assertEqual(scaling.launcher({}), scaling.LAUNCHER)
        line = "skyforge: measurements graph_bytes=125 graph_written=80 graph_verified=1"
        self.assertEqual(scaling.graph_counters(line),
                         dict(graph_bytes=125, graph_written=80, graph_verified=1))
        for malformed in (line + "\n" + line, line.replace("80", "126"), line[:-1] + "2",
                          line.replace("80", "-1"), line + "0e-1", line.split(" graph_written=")[0]):
            with self.assertRaises(ValueError):
                scaling.graph_counters(malformed)

    def test_experimental_compiler_options(self):
        args = SimpleNamespace(stage_objects="directory", incremental_link=False, prefetch_hir=False,
                               graph_writes=None, object_batch="overlap", isolate_cgu=None, modes=["session"])
        with self.assertRaises(ValueError):
            scaling.experiment(args)
        args.incremental_link = True
        self.assertEqual(scaling.experiment(args), dict(SKYFORGE_OBJECT_STAGE="1",
                                                        SKYFORGE_BATCH_CGU="overlap"))
        args.stage_objects = "tag"
        self.assertEqual(scaling.experiment(args)["SKYFORGE_OBJECT_STAGE"], "tag")
        args.prefetch_hir = True
        args.frontend_jobs = 1
        with self.assertRaises(ValueError):
            scaling.experiment(args)
        args.frontend_jobs = 2
        self.assertEqual(scaling.experiment(args)["SKYFORGE_PREFETCH_HIR"], "1")
        args.isolate_cgu = "one"
        self.assertEqual(scaling.experiment(args)["SKYFORGE_CGU_ISOLATION"], "one")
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
            with self.assertRaises(RuntimeError):
                scaling.reused_objects(root, env, prior)
            current = inc / "cargo-measured/s-after"
            current.mkdir()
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

    def test_wave_counters(self):
        metrics = scaling.wave_metrics(dict(
            wall_us=1_250_000, tree_cpu_us=5_000_000, sampled_peak_private_bytes=2**31,
            observed_cpu_us={"rustc/@file": 2_500_000, "rustc/probe": 100_000,
                             "link": 200_000, "rust-lld": 700_000,
                             "skyforge-cargo": 1_300_000, "other": 200_000}))
        self.assertEqual(metrics, dict(wall_s=1.25, cpu_s=5, peak_private_gib=2,
                                       compiler_cpu_s=2.6, linker_cpu_s=0.9, cargo_cpu_s=1.3))

    def test_process_windows(self):
        row = dict(process_spans_us=[
            ("link", 800000, 900000, 50000), ("rustc/probe", 1, 20, 0),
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
        for case in ("mixed profile", "unexpected setting", "missing database", "empty database"):
            with self.subTest(case=case), tempfile.TemporaryDirectory() as tmp:
                header, *rows = map(json.loads, incremental.read_text("utf-8").splitlines())
                row = next(r for r in rows if r["mode"] == "session" and r["scenario"] == "edit")
                if case == "mixed profile":
                    header["lto_off"] = True
                elif case == "unexpected setting":
                    header["session_options"]["SKYFORGE_JOBS"] = "1"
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
                     "failed tests", "stale", "lost graph", "missing counter"):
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
                path = Path(temp) / "samples.jsonl"
                path.write_text("\n".join(map(json.dumps, rows)), encoding="utf-8")
                with self.assertRaises(ValueError):
                    list(scaling.summaries(path))


if __name__ == "__main__":
    unittest.main()
