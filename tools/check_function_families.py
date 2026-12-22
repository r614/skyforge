"""Scoped native-object probes for the prepared Rust 1.100.1 partitioner."""
import argparse
import os
from pathlib import Path
import re
import shutil
from statistics import median
import tempfile

from check_functions import program
from check_persistent import FOLDER, SUFFIX, cargo, environment, products, run
from rustc import ROOT

LINK_SUFFIX = "-fedcba9876543210"
SEED_KEY = "0000000000000011"


def trait_program(delta, extra):
    # One default method's two instantiations belong to different home
    # modules because rustc places trait methods with their self types.
    text = f"""#![recursion_limit="512"]
trait Offset {{
    const STEP: u64;
    #[inline(never)] fn adjust(&self, x: u64) -> u64 {{ x + Self::STEP + {delta} }}
}}
"""
    for name, step in (("left", 17 + extra), ("right", 29)):
        text += f"mod {name} {{ pub struct Input;\n"
        text += f"impl super::Offset for Input {{ const STEP: u64 = {step}; }}\n"
        for i in range(72):
            text += f"#[inline(never)] fn f{i}<T: Into<u64>>(x:T) -> u64 {{ x.into() * {i+1} }}\n"
        text += "pub fn sum(x:u32) -> u64 { " + " + ".join(f"f{i}(x)" for i in range(72)) + " }}\n"
    return text + """
#[test] fn check() {
    let delta: u64 = std::env::var("DELTA").unwrap().parse().unwrap();
    let extra: u64 = std::env::var("EXTRA").unwrap().parse().unwrap();
    let x = std::hint::black_box(3u32);
    assert_eq!(left::sum(x), 3 * 72 * 73 / 2);
    assert_eq!(right::sum(x), 3 * 72 * 73 / 2);
    assert_eq!(left::Input.adjust(x as u64), 3 + 17 + extra + delta);
    assert_eq!(right::Input.adjust(x as u64), 3 + 29 + delta);
}
"""


def source(case, units, delta, extra):
    if case == "trait":
        return trait_program(delta, extra)
    text = program(delta, 128, extra)
    if case == "link":
        # Force ordinary merges, then add one module after establishing
        # the two dedicated names and the initial delta-link layout.
        checks = []
        for i in range(units + 1 + int(delta == 4)):
            text += f"mod fixed{i} {{ #[inline(never)] pub fn keep(x:u32) -> u32 {{ x ^ {i} }} }}\n"
            checks.append(f"assert_eq!(fixed{i}::keep(x), x ^ {i});")
        return text.replace("let expected:", "\n".join(checks) + "\nlet expected:")
    if case == "lib":
        if units == 8:
            # Force the full layout. The separate rmeta file in the map
            # must not count against rustc's eight native codegen units.
            text += "".join(
                f"pub mod fixed{i} {{ #[inline(never)] pub fn keep(x:u32) -> u32 {{ x ^ {i} }} }}\n"
                for i in range(9))
        return text.replace("#[test]\nfn check()", "pub fn exercise()").replace(
            "fn changed<T", "pub fn changed<T")
    if case == "bin":
        return text.replace("#[test]\nfn check()", "fn main()")
    return text


def verify(root, case, out, settings, delta, extra, crate="families"):
    expected = 0
    for i in range(128):
        val = 3 * (1 + i + (extra if i == 0 else 0))
        shift = i % 64
        expected ^= ((val << shift) | (val >> (64 - shift))) & ((1 << 64) - 1)
    env = dict(settings, DELTA=str(delta), EXTRA=str(extra), EXPECTED=str(expected))
    if case == "lib":
        # Link a separate ordinary rustc consumer. Exercise both an exported
        # instantiation and a new generic argument in the consuming crate.
        (root / "consumer.rs").write_text("""
fn main() {
    families::exercise();
    let d: u64 = std::env::var("DELTA").unwrap().parse().unwrap();
    assert_eq!(families::changed(std::hint::black_box(9u32)), 9 + d);
    assert_eq!(families::changed(std::hint::black_box(5u8)), 5 + d);
}
""")
        run([cargo(env).with_name("rustc" + SUFFIX), "consumer.rs", "--edition=2021",
             "--extern", f"families={out / 'libfamilies.rlib'}", "--out-dir", out], root, env)
    binary = "consumer" if case == "lib" else crate
    if case == "link":
        binary += LINK_SUFFIX
    run([out / (binary + SUFFIX)], root, env,
        required_stdout=None if case in ("bin", "lib") else "test result: ok. 1 passed")


def seed(src, dst):
    # Only native outputs are linked. Source trees and metadata remain private.
    def copy(current, new):
        if Path(current).suffix == ".o":
            os.link(current, new)
        else:
            shutil.copy2(current, new)
    shutil.copytree(src, dst, copy_function=copy)


def check_seed_fallback(history, donor, tree, cache, command, settings, delta, extra):
    # A case variant could alias a legitimate object on NTFS. Simulate a
    # separate malformed inventory and require a fresh, correct compile.
    bad = history / "base-0000000000000044"
    seed(donor, bad)
    session, = bad.glob("families-*/s-*/work-products.bin")
    with (session.parent / ("sff1" + "A" * 32 + ".o")).open("xb") as f:
        f.write(b"invalid")
    cold = history / "tree-0000000000000055"
    cold.mkdir()
    invalid = command.copy()
    invalid[1] = "--skyforge-seed=0000000000000044"
    invalid[invalid.index(f"-Cincremental={cache}")] = f"-Cincremental={cold}"
    _, rejected = run(invalid, tree, settings)
    assert "seed_selected=0 seed_loaded=0" in rejected, rejected
    assert not list(cold.glob("families-*/s-*/sff1*.o"))
    verify(tree, "seed", tree / "auto", settings, delta, extra)


def native_objects(cache, crate="families"):
    unit, = cache.glob(crate + "-*")
    objects = {k: v for k, v in products(unit).items() if k.endswith(".o")}
    dedicated = {k for k in objects if re.fullmatch(r"sff1[0-9a-f]{32}\.o", k)}
    folder = max(unit.glob("s-*/work-products.bin")).parent
    return objects, dedicated, folder


def limits(root, driver, env):
    # Two simultaneous edits earn a second slot only in one primary home,
    # and only when the quarter-cap limit permits it.
    for crate, case, units, wanted in [
        ("primary", "pair", 8, 2),
        ("quarter", "pair", 4, 1),
        ("dependency", "pair", 8, 1),
        ("separate", "trait", 8, 1),
        ("build_script_custom", "bin", 8, 0),
    ]:
        settings = dict(env, SKYFORGE_FUNCTIONS="auto")
        if crate == "dependency":
            settings.pop("CARGO_PRIMARY_PACKAGE")
        out = root / crate
        out.mkdir()
        cache = out / "incremental"
        for step in (0, 1):
            extra = 0 if case == "trait" else step
            (root / "lib.rs").write_text(source(case, units, step, extra))
            kind = "--crate-type=bin" if case == "bin" else "--test"
            ms, log = run([driver, kind, "lib.rs", "--crate-name", crate, "-Copt-level=3",
                           f"-Ccodegen-units={units}", f"-Cincremental={cache}", "--out-dir", out],
                          root, settings)
            verify(root, case, out, settings, step, extra, crate)
            objects, dedicated, _ = native_objects(cache, crate)
            assert len(objects) == units and len(dedicated) == step * wanted, log
        print(crate, ms, "ms", "objects", len(objects), "dedicated", len(dedicated))


def growth(root, driver, units, env):
    # No standard library roots or harness. Each public module contributes
    # exactly one ordinary unit, in addition to the crate's root unit.
    env = dict(env, SKYFORGE_FUNCTIONS="auto", SKYFORGE_CGU_GROUPS="caller")
    cache = root / "incremental"
    old = {}
    for step, added in enumerate((0, 0, 1, 2, 3, 2, 1, 0)):
        count = units - 3 + added
        delta = 100 if step else 0
        text = "#![no_std]\n"
        for i in range(72):
            value = i + 10 + (delta if i < 2 else 0)
            text += f"#[inline(never)] pub fn f{i}(x:u32) -> u32 {{ x ^ {value} }}\n"
        for i in range(count):
            text += f"pub mod m{i} {{ #[inline(never)] pub fn keep(x:u32) -> u32 {{ x ^ {400+i} }} }}\n"
        (root / "lib.rs").write_text(text)
        ms, log = run([driver, "--crate-type=rlib", "--emit=dep-info,metadata,link", "lib.rs",
                       "--crate-name", "families", "-Copt-level=3", f"-Ccodegen-units={units}",
                       f"-Cincremental={cache}"], root, env)
        objects, dedicated, folder = native_objects(cache)
        assert len(objects) == (units if step else units - 2), log
        assert len(dedicated) == (2 if step else 0), log
        if step >= 2:
            assert "families split=2 retained=2 instances=2" in log, log
            assert {k: objects[k] for k in dedicated} == old, log
        if added:
            assert f"group_inputs={count+1} group_count={units-2} " in log, log
        old = {k: objects[k] for k in dedicated}
        # Link a stock rustc consumer and exercise both edited functions,
        # the unchanged neighbors and every currently exported module.
        checks = ["fn main() { let x = std::hint::black_box(7u32);"]
        for i in range(72):
            literal = (110 if step and i < 2 else 10) + i
            checks.append(f"assert_eq!(families::f{i}(x), {7 ^ literal});")
        for i in range(count):
            checks.append(f"assert_eq!(families::m{i}::keep(x), {7 ^ (400+i)});")
        (root / "consumer.rs").write_text("\n".join(checks) + "}")
        run([cargo(env).with_name("rustc" + SUFFIX), "consumer.rs", "--edition=2021",
             "--extern", "families=libfamilies.rlib"], root, env)
        run([root / ("consumer" + SUFFIX)], root, env)
        print("growth", step, ms, "ms", "ordinary inputs", count+1,
              "native", len(objects), "dedicated reused", 2 if step >= 2 else 0,
              "dedicated bytes", sum((folder / k).stat().st_size for k in dedicated))


def probe(root, driver, case, units):
    env = dict(environment(), SKYFORGE_BACKEND_JOBS="2", SKYFORGE_LLD_JOBS="1",
               SKYFORGE_SESSION_DRIVER="1", CARGO_PRIMARY_PACKAGE="1", RUST_TEST_THREADS="1")
    if case == "growth":
        return growth(root, driver, units, env)
    if case == "limits":
        return limits(root, driver, env)
    args = {"lib": ["--crate-type=rlib", "--emit=dep-info,metadata,link"],
            "bin": ["--crate-type=bin"]}.get(case, ["--test"])
    modes = ("auto", "single") if case == "pair" else ("auto",)
    prior = {}
    times = {mode: [] for mode in modes}
    parent = root / "first"
    parent.mkdir()
    tree = parent
    history = root / "unit-0000000000000022"
    donor_cache = parent / "auto/incremental"
    for step in range(6):
        delta = min(step, 4)
        extra = (0 if step < 5 else 1) if case == "trait" else step
        if case in ("peer", "seed") and step == 5:
            tree = root / "second"
            tree.mkdir()
            if case == "peer":
                seed(donor_cache, tree / "auto/incremental")
            else:
                history.mkdir()
                donor_cache = donor_cache.rename(history / f"base-{SEED_KEY}")
        (tree / "lib.rs").write_text(source(case, units, delta, extra))
        for mode in (modes if step % 2 else reversed(modes)):
            out = tree / mode
            out.mkdir(exist_ok=True)
            flags = []
            cache = Path(mode) / "incremental"
            if case in ("peer", "seed"):
                flags = ["--skyforge-remap-cwd", f"--remap-path-prefix={tree}=/skyforge/src"]
            if case == "seed":
                flags.append("--emit=dep-info,link")
                if step == 5:
                    flags.insert(0, f"--skyforge-seed={SEED_KEY}")
                    cache = history / "tree-0000000000000033"
                    cache.mkdir()
            command = [driver, *flags, *args, "lib.rs",
                       "--crate-name", "families", "-Copt-level=3", f"-Ccodegen-units={units}",
                       f"-Cincremental={cache}", "--out-dir", mode]
            settings = dict(env, SKYFORGE_FUNCTIONS=mode)
            if case == "lib":
                # Native direct-driver calls bypass the prepared launcher,
                # which selects caller grouping for primary libraries.
                settings["SKYFORGE_CGU_GROUPS"] = "caller"
            if case == "link":
                settings.update(SKYFORGE_CGU_GROUPS="adapt", SKYFORGE_MSVC_INCREMENTAL="force",
                                SKYFORGE_OBJECT_STAGE="group" if step < 3 else "delta")
                command.extend(["-C", f"extra-filename={LINK_SUFFIX}"])
            ms, log = run(command, tree, settings)
            verify(tree, case, out, settings, delta, extra)
            current, dedicated, folder = native_objects(tree / cache)
            assert 0 < len(current) <= units
            previous = prior.get(mode, {})
            dirty = {k for k, v in current.items() if previous.get(k) != v}
            trace = re.search(r"families split=(\d+) retained=(\d+) instances=(\d+)", log)
            print(case, mode, step, ms, "ms", "dirty", len(dirty),
                  "bytes", sum((folder / k).stat().st_size for k in dirty),
                  "dedicated reused", len(dedicated - dirty), trace.group() if trace else "")
            if case == "link":
                expected = units - len(dedicated) if step < 3 else int(step >= 4)
                assert f"anchors={expected} planned={expected}" in log, log
                assert f"group_count={units - len(dedicated)} " in log, log
                if step == 3:
                    baseline = (folder / "skyforge-link-v1.bin").read_bytes()
                if step > 3:
                    assert (folder / "skyforge-link-v1.bin").read_bytes() == baseline
                    assert (folder / "skyforge-groups-v2.bin").read_bytes() != baseline
            if not step:
                assert not dedicated
            elif step == 1 and case == "trait" and units == 8:
                assert len(dedicated) == 1, log
            else:
                assert len(dedicated) == (2 if mode == "auto" else 1), log
                assert trace, log
                if mode == "auto":
                    assert int(trace[3]) == (2 if case == "trait" else 3), trace.group()
                    if case == "pair" and step >= 2:
                        assert int(trace[2]) == 2, trace.group()
                    if case == "lib" and units == 8:
                        assert "group_count=6 plan_reused=1" in log, log
                    if step == 5:
                        assert len(dedicated - dirty) == 1 and len(dedicated & dirty) == 1, dirty
                        if case == "seed":
                            assert "seed_selected=1 seed_loaded=1" in log, log
                            check_seed_fallback(history, donor_cache, tree, cache, command,
                                                settings, delta, extra)
                        if case in ("peer", "seed"):
                            donor, = donor_cache.glob("families-*")
                            saved = {k: v for k, v in products(donor).items() if k.endswith(".o")}
                            assert saved == previous, "peer changed the originating objects"
                    elif step > 2:
                        assert dedicated <= dirty and set(current) - dedicated - dirty, dirty
            if 2 <= step <= 4:
                times[mode].append(ms)
            prior[mode] = current
    print(case, "median simultaneous edit ms", {k: median(v) for k, v in times.items()})


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--case", required=True,
                        choices=("pair", "trait", "lib", "bin", "peer", "link", "seed", "growth", "limits"))
    parser.add_argument("--units", type=int, choices=(8, 32))
    parser.add_argument("--driver", type=Path)
    parser.add_argument("--cpus", type=int, nargs="+")
    args = parser.parse_args()
    deep = args.case in ("link", "seed")
    if deep and os.name != "nt":
        parser.error("the link and seed cases need an MSVC driver")
    if args.driver is None:
        folder = ROOT / "target/experiment/release" if deep else FOLDER
        args.driver = folder / ("skyforge-rustc" + SUFFIX)
    if args.units is None:
        args.units = 8 if args.case in ("link", "growth") else 32
    if args.cpus:
        from profile_edit import limit_cpus
        limit_cpus(args.cpus)
    with tempfile.TemporaryDirectory() as tmp:
        probe(Path(tmp), args.driver.resolve(), args.case, args.units)
