"""Check paired and three-way report selection using archived measurements."""
from io import StringIO
import json
from pathlib import Path
import unittest

import render_scaling as view


BASE = Path(__file__).resolve().parents[1] / "docs/results/windows"


class Pair:
    """Select two measured arms in memory without editing an archive."""

    def __init__(self, path, control):
        with path.open(encoding="utf-8-sig") as stream:
            self.header, *rows = map(json.loads, stream)
        self.header["modes"] = ["session", control]
        if control == "cargo":
            self.header.pop("sccache")
        self.rows = [r for r in rows if r["mode"] in self.header["modes"]]

    def open(self, *, encoding):
        return StringIO("\n".join(map(json.dumps, [self.header, *self.rows])))


class PairedReport(unittest.TestCase):
    def test_comparison_requires_exact_controls(self):
        source = BASE / "warm-3.jsonl"
        for control, other in (("cargo", "sccache"), ("sccache", "cargo")):
            pair = Pair(source, control)
            config, runs, _ = view.compact(pair, control=control)
            self.assertEqual(bool(config["sccache"]), control == "sccache")
            self.assertEqual(len(runs), 6)
            self.assertEqual({r["mode"] for r in runs}, {control, "session"})
            for inputs, requested in (([pair], None), ([pair], other), ([pair], "session"),
                                      ([source], control), ([pair, Pair(source, other)], control),
                                      ([pair, source], control)):
                with self.assertRaises(ValueError):
                    view.render(inputs, control=requested, collection=True)

    def test_collection_keeps_comparisons_separate(self):
        for control in ("cargo", "sccache"):
            pairs = [Pair(BASE / name, control) for name in ("warm-3.jsonl", "tuning/delta256-wide3.jsonl")]
            with self.assertRaises(ValueError):
                view.render(pairs, control=control)
            html = view.render(pairs, collection=True, control=control)
            data, _ = json.JSONDecoder().raw_decode(html.split("const studies=", 1)[1])
            self.assertEqual([s["study"] for s in data], ["local", "delta"])
            for study in data:
                self.assertEqual({r["mode"] for r in study["runs"]}, {control, "session"})
                self.assertEqual(bool(study["cache"]), control == "sccache")
            pairs[-1].header["logical_cpus"] += 1
            with self.assertRaises(ValueError):
                view.render(pairs, collection=True, control=control)

    def test_retained_and_slot_settings(self):
        source = BASE / "tuning/traits256-control10.jsonl"
        with source.open(encoding="utf-8-sig") as stream:
            header = json.loads(stream.readline())
        retained = header["session_options"]
        slots = dict(retained, SKYFORGE_BATCH_CGU="slots", SKYFORGE_OBJECT_STAGE="journal",
                     SKYFORGE_CGU_GROUPS="pool")
        for opts, pattern, name in ((retained, "single", "retained"), (slots, "module", "slots")):
            info = dict(header, edit_pattern=pattern, session_options=opts)
            self.assertEqual(view.comparison_settings(info, source), (name, name == "slots", "force"))
            traced = dict(info, session_options=dict(opts, SKYFORGE_INPUT_IO="1"))
            self.assertEqual(view.comparison_settings(traced, source), (name, name == "slots", "force"))
            for bad in (dict(info, edit_pattern="mixed"), dict(info, codegen_units=64),
                        dict(info, diagnostics=True),
                        dict(info, session_options=dict(opts, SKYFORGE_INPUT_IO="bad")),
                        dict(info, session_options=dict(opts, SKYFORGE_CHECKPOINT_INTERVAL="3")),
                        dict(info, session_options=dict(opts, SKYFORGE_JOBS="3")),
                        dict(info, session_options=dict(opts, SKYFORGE_MSVC_INCREMENTAL="1"))):
                with self.assertRaises(ValueError):
                    view.comparison_settings(bad, source)

    def test_measured_copy_detail(self):
        path = BASE / "tuning/retained256-wide3.jsonl"
        config, rows, _ = view.compact(path)
        self.assertFalse(config["input_io"])
        edited, = [r for r in rows if r["mode"] == "session" and r["scenario"] == "edit"]
        first, *_, last = edited["detail"]
        self.assertEqual((first["existing"], first["bitcode"], first["deferred"]), (759, 765, 3))
        self.assertEqual((last["existing"], last["bitcode"], last["deferred"]), (759, 0, 0))
        self.assertGreater(first["frontend_s"], 0)
        self.assertGreater(first["object_ms"], 0)
        self.assertNotIn("copies", first)
        with path.open(encoding="utf-8-sig") as stream:
            row = next(r for r in map(json.loads, stream)
                       if r.get("mode") == "session" and r["scenario"] == "edit")
        row["input_costs"] = [
            dict(hashed_objects=2, hashed_bytes=size, copied_objects=1, copied_bytes=17,
                 object_links=1, alias_links=2)
            for size in (31, 37, 41)
        ]
        self.assertEqual(view.compiler_detail(row), dict(first, copies=3, copy_bytes=51, hash_bytes=109, links=9))


if __name__ == "__main__":
    unittest.main()
