"""Cross-check typed rustc results on a small offline trait-dispatch fixture."""
import argparse
import hashlib
import json
from pathlib import Path
import tempfile

from check_persistent import FOLDER, SUFFIX, cargo, environment, latest_session, products, run
from profile_edit import limit_cpus, numbers


def support(root, compiler, settings, variant):
    # Replace the dependency in place. Keep its crate name, package metadata
    # and filename fixed, including when a blanket impl takes over.
    base = """
pub trait Project {
    type Word;
    fn remote(&self) -> u32;
}
pub struct Token<const N: u32>;
"""
    if variant == "blanket":
        base += """
pub trait Bound { const VAL: u32; }
impl<const N: u32> Bound for Token<N> { const VAL: u32 = N; }
impl<T: Bound> Project for T {
    type Word = u64;
    fn remote(&self) -> u32 { T::VAL + 7 }
}
"""
    elif variant != "absent":
        base += """
impl<const N: u32> Project for Token<N> {
    type Word = u16;
    fn remote(&self) -> u32 { N + 1 }
}
"""
    (root / "support.rs").write_text(base, encoding="utf-8")
    run([compiler, "--crate-type", "rlib", "--crate-name", "support", "--edition=2021",
         "-Cmetadata=dependency", "support.rs", "-o", "libsupport.rlib"], root, settings)


def source(count, edit, variant, dependency):
    # Both type and const arguments are needed for the answer. A fallback
    # implementation has no override. Its call resolves to the trait default.
    width = "u16" if variant == "arguments" else "u32"
    bonus = 9 if variant == "body" else 0
    offset = 15 if width == "u16" else 5
    special = "impl Convert<u32> for Extra {}" if variant == "default" else """
impl Convert<u32> for Extra {
    fn calculate(&self, value: u32) -> u32 { value + 13 }
}"""
    if variant == "missing":
        special = ""
    declarations = f"""
use support::{{Project, Token}};
#[inline(never)]
fn size<T: Project>(_: T) -> u32 {{
    std::mem::size_of::<T::Word>() as u32
}}
trait Convert<T> {{
    fn calculate(&self, _: T) -> u32 {{ 31 }}
}}
struct Slot<const N: u32>(u32);
impl<const N: u32> Convert<u32> for Slot<N> {{
    fn calculate(&self, value: u32) -> u32 {{ N + self.0 + value + {bonus} }}
}}
impl<const N: u32> Convert<u16> for Slot<N> {{
    fn calculate(&self, value: u16) -> u32 {{ N + self.0 + u32::from(value) + 10 }}
}}
struct Extra;
{special}
"""
    calls = "\n".join(f"    sum += Slot::<{i}>(x).calculate(3{width});" for i in range(count))
    foreign = "\n".join(f"    sum += Token::<{i}>.remote() + size(Token::<{i}>);" for i in range(count))
    test = f"""
#[inline(never)]
fn evaluate(x: u32) -> u32 {{
    let mut sum = {edit};
{calls}
{foreign}
    sum + <Extra as Convert<u32>>::calculate(&Extra, 2)
}}
#[test]
fn result() {{
    let want = std::env::var("EXPECTED").unwrap().parse::<u32>().unwrap();
    assert_eq!(evaluate(std::hint::black_box(2)), want);
    assert_eq!(env!("SOURCE_TAG"), std::env::var("SOURCE_TAG").unwrap());
}}
"""
    expected = edit + sum(range(count)) + count * (offset + bonus) + (31 if variant == "default" else 15)
    expected += sum(range(count)) + count * (15 if dependency == "blanket" else 3)
    return declarations + test, expected


def probe(root, args):
    driver = args.driver.resolve(strict=True)
    settings = environment()
    compiler = cargo(settings).with_name("rustc" + SUFFIX)
    store = root / "semantic"
    inc = "target/frontend-v1/results"
    arguments = ["--test", "lib.rs", "--crate-name", "methods", "--edition=2021",
                 f"-Cincremental={inc}", "-Ccodegen-units=4", "-Cmetadata=methods",
                 "--out-dir", "target", "--extern", "support=../libsupport.rlib"]
    prior = {}
    dependency = "direct"
    support(root, compiler, settings, dependency)

    def check(case, name, edit, variant="base", mode="1", *, share=True, loaded=False):
        # Timing compares two disjoint pools and matched source/env changes.
        arm = ("a" if mode == "off" else "b") if args.timing else ""
        tree = root / (arm + name)
        (tree / "target").mkdir(parents=True, exist_ok=True)
        text, want = source(args.types, edit, variant, dependency)
        (tree / "lib.rs").write_text(text, encoding="utf-8")
        binary = tree / "target" / ("methods" + SUFFIX)
        binary.unlink(missing_ok=True)
        env = dict(settings, SKYFORGE_BACKEND_JOBS="1", SKYFORGE_LLD_JOBS="1",
                   CARGO_PRIMARY_PACKAGE="1", CARGO_CRATE_NAME="methods",
                   SKYFORGE_TYPED_QUERIES=mode, EXPECTED=str(want),
                   SOURCE_TAG=f"{name}-{edit}", RUST_TEST_THREADS="1")
        if share:
            env.update(SKYFORGE_SESSION_DRIVER="1", SKYFORGE_FRONTEND_DIR=str(store / arm))
        invalid = variant == "missing" or dependency == "absent"
        exe = compiler if mode == "stock" else driver
        wall, log = run([exe, *arguments], tree, env, success=not invalid)
        assert ("semantic restored=1" in log) == loaded, log
        fields = {}
        if mode not in ("off", "stock"):
            trace, = (line for line in log.splitlines() if line.startswith("skyforge: instances "))
            projections, = (line for line in log.splitlines() if line.startswith("skyforge: projections "))
            fields["foreign"], = numbers(log, "foreign")
            for key in ("written", "payload_bytes", "providers", "restored", "audited"):
                fields[key], = numbers(trace, key)
                fields["projection_" + key], = numbers(projections, key)
            unused = "restored" if mode == "audit" else "audited"
            assert fields[unused] == fields["projection_" + unused] == 0, fields
            assert fields["written"] + fields["projection_written"] <= 2048, fields
            if not invalid:
                assert fields["written"] >= args.types and fields["payload_bytes"], fields
                if case in ("audit", "peer", "body", "warm", "repair", "after_typed", "blanket_audit"):
                    hits = fields["audited" if mode == "audit" else "restored"]
                    assert min(fields["foreign"], hits - fields["foreign"]) >= args.types, fields
                if case in ("producer", "plain_seed", "after_stock"):
                    assert fields["restored"] == fields["projection_restored"] == 0, fields
                if case in ("audit", "peer", "body"):
                    kind = "audited" if mode == "audit" else "restored"
                    assert fields["projection_" + kind] >= args.types, fields
        if not invalid and mode != "stock":
            fields["compiler_cpu_us"] = sum(numbers(log, k + "_end_us")[0] -
                                            numbers(log, k + "_start_us")[0]
                                            for k in ("user", "kernel"))
            for phase in ("through_expansion", "analysis", "submit", "join", "link"):
                fields[phase + "_us"], = numbers(log, phase + "_us")
        if invalid:
            assert "E0277" in log and not binary.exists(), log
        else:
            run([binary], tree, env, required_stdout="test result: ok. 1 passed")
            folder, = (tree / inc).glob("methods-*")
            fields["query_bytes"] = (latest_session(folder) / "query-cache.bin").stat().st_size
            current = {k: v for k, v in products(folder).items() if k.endswith(".o")}
            fields["retained"] = sum(prior.get(tree, {}).get(k) == v for k, v in current.items())
            if case in ("stock", "after_stock"):
                assert fields["retained"], fields
            prior[tree] = current
        print(json.dumps(dict(case=case, mode=mode, edit=edit, wall_ms=wall, checkpoint=loaded,
                              error=invalid, **fields)), flush=True)
        return fields

    if args.timing:
        for mode in ("off", "1"):
            check("producer", "donor", 0, mode=mode)
        for i in range(1, 5):
            for mode in (("off", "1") if i % 2 else ("1", "off")):
                check("peer", f"peer-{i}", i, mode=mode, loaded=True)
        for i in range(5, 9):
            for mode in (("off", "1") if i % 2 else ("1", "off")):
                check("warm", "peer-4", i, mode=mode)
        return
    check("producer", "donor", 0)
    files = [p for p in store.rglob("*") if p.is_file()]
    assert sorted(p.name for p in files) == ["dep-graph.bin", "query-cache.bin"]
    before = {p: hashlib.sha256(p.read_bytes()).digest() for p in files}
    check("control", "control", 1, mode="off", loaded=True)
    audit = check("audit", "audit", 1, mode="audit", loaded=True)
    peer = check("peer", "peer", 1, loaded=True)
    assert peer["providers"] < audit["providers"]
    assert peer["projection_providers"] < audit["projection_providers"]
    check("body", "body", 2, "body", loaded=True)
    check("warm", "peer", 3)
    check("changed_arguments", "peer", 4, "arguments")
    check("removed_override", "peer", 5, "default")
    check("deleted_impl", "peer", 6, "missing")
    check("repair", "peer", 7)
    dependency = "blanket"
    support(root, compiler, settings, dependency)
    changed = check("new_dependency", "peer", 8)
    assert changed["foreign"] < peer["foreign"]
    check("blanket_audit", "peer", 9, mode="audit")
    check("new_dependency_from_donor", "fork", 10, loaded=True)
    dependency = "absent"
    support(root, compiler, settings, dependency)
    check("removed_dependency_impl", "peer", 11)
    dependency = "direct"
    support(root, compiler, settings, dependency)
    check("dependency_repair", "peer", 12)
    assert before == {p: hashlib.sha256(p.read_bytes()).digest()
                      for p in store.rglob("*") if p.is_file()}
    # No cwd remapping for the stock-compiler interoperability sequence.
    # The same incremental directory alternates between the two compilers.
    check("plain_seed", "plain", 0, share=False)
    check("stock", "plain", 1, mode="stock", share=False)
    check("after_stock", "plain", 2, share=False)
    check("after_typed", "plain", 3, share=False)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--driver", type=Path, default=FOLDER / ("skyforge-rustc" + SUFFIX))
    parser.add_argument("--types", type=int, choices=range(8, 65), default=32, metavar="8..64")
    parser.add_argument("--timing", action="store_true", help="alternate typed and unmodified caches serially")
    parser.add_argument("--cpus", type=int, nargs="+")
    opts = parser.parse_args()
    limit_cpus(opts.cpus)
    with tempfile.TemporaryDirectory() as tmp:
        probe(Path(tmp), opts)
