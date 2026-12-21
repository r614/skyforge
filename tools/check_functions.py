"""Alternate regular and isolated partitions on one small, optimized test crate."""
import argparse
from pathlib import Path
import re
from statistics import median
import tempfile

from check_persistent import FOLDER, SUFFIX, environment, products, run


def program(delta, count, neighbor=0):
    # Vary just one body. Changing the assertion with it would invalidate
    # the caller, so supply the independent oracle at execution time.
    helpers = "".join(
        f"#[inline(never)] fn g{i}<T: Into<u64>>(x: T) -> u64 "
        f"{{ x.into().wrapping_mul({i + 1 + (neighbor if i == 0 else 0)}).rotate_left({i}) }}\n"
        for i in range(count))
    calls = " ^ ".join(f"g{i}(x)" for i in range(count))
    return '#![recursion_limit="512"]\n' + helpers + f"""
#[inline(never)]
fn changed<T: Into<u64>>(x: T) -> u64 {{ x.into() + {delta} }}
#[test]
fn check() {{
    let x = std::hint::black_box(3u32);
    let expected: u64 = std::env::var("EXPECTED").unwrap().parse().unwrap();
    assert_eq!({calls}, expected);
    assert_eq!(changed(x), std::env::var("DELTA").unwrap().parse::<u64>().unwrap() + 3);
    assert_eq!(changed(std::hint::black_box(7u16)),
               std::env::var("DELTA").unwrap().parse::<u64>().unwrap() + 7);
}}
"""


def probe(root, units, count=128, neighbors=False, driver=None):
    env = dict(environment(), SKYFORGE_BACKEND_JOBS="2", SKYFORGE_TEST_RUNTIME="1",
               SKYFORGE_SESSION_DRIVER="1", SKYFORGE_LLD_JOBS="1")
    driver = driver.resolve() if driver else FOLDER / ("skyforge-rustc" + SUFFIX)
    original = {}
    control = "single" if neighbors else "off"
    repeated = range(3, 7) if neighbors else range(2, 6)
    times = {control: [], "auto": []}
    backend = {control: [], "auto": []}
    primary = {}
    for step in range(8):
        delta = min(step, 1 if neighbors else 5)
        neighbor = max(0, min(step, 6) - 1) if neighbors else int(step >= 6)
        source = program(delta, count, neighbor)
        if step == 7:
            source = source.replace("changed", "renamed")
        (root / "lib.rs").write_text(source)
        for mode in ((control, "auto") if step % 2 else ("auto", control)):
            if step >= 6 and mode == "off":
                continue
            out = root / mode
            out.mkdir(exist_ok=True)
            cache = out / "incremental"
            args = [driver, "--test", "lib.rs", "--crate-name", "families",
                    "-Copt-level=3", f"-Ccodegen-units={units}",
                    f"-Cincremental={cache}", "--out-dir", out]
            child = env if mode == "auto" else dict(env, SKYFORGE_FUNCTIONS="0" if mode == "off" else mode)
            ms, log = run(args, root, child)
            expected = 0
            for i in range(count):
                value = 3 * (i + 1 + (neighbor if i == 0 else 0))
                shift = i % 64
                expected ^= ((value << shift) | (value >> (64 - shift))) & ((1 << 64) - 1)
            run([out / ("families" + SUFFIX), "--test-threads=1"], root,
                dict(env, DELTA=str(delta), EXPECTED=str(expected)))
            (unit,) = cache.glob("families-*")
            current = products(unit)
            assert 0 < sum(n.endswith(".o") for n in current) <= units
            previous = original.get(mode, {})
            original[mode] = current
            dirty = [n for n, row in current.items() if n.endswith(".o") and previous.get(n) != row]
            row = re.search(r"families split=(\d+) retained=(\d+) instances=(\d+)", log)
            span = sum(map(int, re.findall(r"backend (?:submit|join)_us=(\d+)", log))) / 1000
            directory = max(unit.glob("s-*/work-products.bin")).parent
            print(mode, step, ms, "ms", "submit + join", span, "new objects", len(dirty),
                  "bytes", sum((directory / n).stat().st_size for n in dirty),
                  row.group() if row else "")
            dedicated = {n for n in current if n.startswith("sff1") and n.endswith(".o")}
            if mode == "off" or not step:
                assert not any(n.startswith("sff1") for n in current)
            elif step == 7:
                assert primary[mode] not in current, dedicated
                if mode == "auto":
                    assert dedicated.intersection(previous), dedicated
            elif step >= (2 if neighbors else 6):
                assert len(dedicated) == (2 if mode == "auto" else 1), log
                first = primary[mode]
                assert previous[first] == current[first], dirty
                if mode == "auto":
                    assert (dedicated - {first}).issubset(dirty), dirty
                    if units == 8:
                        assert "group_count=6 plan_reused=1" in log, log
                    if neighbors and step > 2:
                        assert len(dirty) == 1, dirty
            else:
                primary[mode], = dedicated
                assert row and row.groups() == ("1", str(int(delta > 1)), "2"), log
                assert any(n.startswith("sff1") for n in dirty), dirty
                if units == 8:
                    assert "group_count=7 plan_reused=1" in log, log
            if step in repeated:
                times[mode].append(ms)
                backend[mode].append(span)
                if mode == "auto":
                    assert any(n.endswith(".o") and not n.startswith("sff1")
                               and previous.get(n) == row for n, row in current.items())
    print("median repeated edit ms", {k: median(v) for k, v in times.items()})
    print("median submit + join ms", {k: median(v) for k, v in backend.items()})


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--units", type=int, choices=[8, 32], default=32)
    parser.add_argument("--neighbors", action="store_true", help="edit two definitions in one home unit")
    parser.add_argument("--driver", type=Path)
    parser.add_argument("--cpus", type=int, nargs="+")
    args = parser.parse_args()
    if args.cpus:
        from profile_edit import limit_cpus
        limit_cpus(args.cpus)
    with tempfile.TemporaryDirectory() as tmp:
        probe(Path(tmp), args.units, neighbors=args.neighbors, driver=args.driver)
