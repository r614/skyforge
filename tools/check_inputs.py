"""Check native object counters and checkpoint grouping without compiling a fixture."""
import unittest

import input_costs as inputs


EMPTY = dict.fromkeys(inputs.FIELDS, 0)
SAMPLE = dict(hashed_objects=4, hashed_bytes=7, copied_objects=1, copied_bytes=5,
              object_links=2, alias_links=1)
BATCH = dict(retained_objects=3, equal_aliases=1, new_aliases=1)


class InputCosts(unittest.TestCase):
    def test_file_spans(self):
        text = "skyforge: file hash thread=7 start=1 end=50001\nskyforge: measurements slow_files=1\n"
        events = inputs.waits(text)
        self.assertEqual(events, [dict(op="hash", thread=7, start=1, end=50001)])
        row = dict(input_waits=[events], compiler_phases=[dict(parsed=dict(us=1), linked=dict(us=50001))])
        inputs.check_waits(row, 1)
        for change in (dict(op="unknown"), dict(thread=False), dict(start=0), dict(end=50000), dict(end=50002)):
            with self.assertRaises(ValueError):
                inputs.check_waits(dict(row, input_waits=[[dict(events[0], **change)]]), 1)
        for invalid in ("", text * 2, text.replace("files=1", "files=0"), text.replace("end=", "bad=")):
            with self.assertRaises(ValueError):
                inputs.waits(invalid)

    def test_empty_objects_and_optional_batches(self):
        inputs.check(dict(input_costs=[EMPTY, dict(EMPTY, hashed_objects=1)]), 2)
        inputs.check(dict(input_costs=[EMPTY, SAMPLE, SAMPLE], object_batches=[
            None, dict(batched_cgus=2), BATCH]), 3)

    def test_missing_and_invalid_measurements(self):
        for costs in (None, {}, [], [None], [EMPTY, EMPTY], [dict(EMPTY, unknown=0)],
                      [dict(EMPTY, hashed_bytes=1)], [dict(EMPTY, copied_bytes=1)]):
            with self.assertRaises(ValueError):
                inputs.check(dict(input_costs=costs), 1)
        with self.assertRaises(ValueError):
            inputs.check({}, 1)
        for field in inputs.FIELDS:
            missing = SAMPLE.copy()
            del missing[field]
            for item in (missing, *(dict(SAMPLE, **{field: v}) for v in (-1, True, 0.5))):
                with self.assertRaises(ValueError):
                    inputs.check(dict(input_costs=[item]), 1)

    def test_batch_invariants_are_per_compiler(self):
        for bad in (dict(BATCH, equal_aliases=2), dict(BATCH, new_aliases=2),
                    dict(BATCH, retained_objects=True), [], "bad"):
            with self.assertRaises(ValueError):
                inputs.check(dict(input_costs=[SAMPLE, SAMPLE], object_batches=[bad, None]), 2)
        with self.assertRaises(ValueError):
            inputs.check(dict(input_costs=[SAMPLE], object_batches=[]), 1)

    def test_mixed_wave(self):
        row = dict(input_costs=[SAMPLE, EMPTY, SAMPLE], checkpoint_steps=[1, 0, 5])
        grouped = list(inputs.wave(row, 3))
        self.assertEqual(grouped, [
            dict(checkpoint="deferred", compilers=2, **{k: 2 * v for k, v in SAMPLE.items()}),
            dict(checkpoint="full", compilers=1, **EMPTY)])
        self.assertEqual(list(inputs.wave(dict(input_costs=[SAMPLE]), 1)),
                         [dict(checkpoint="unreported", compilers=1, **SAMPLE)])
        for steps in (None, [], [0, 1], [False], [-1]):
            with self.assertRaises(ValueError):
                list(inputs.wave(dict(input_costs=[EMPTY], checkpoint_steps=steps), 1))


if __name__ == "__main__":
    unittest.main()
