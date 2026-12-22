"""Compare reused diagnostic paths to a fresh stock rustc, including across checkouts."""
import argparse
import hashlib
import json
from pathlib import Path
import tempfile

from check_persistent import FOLDER, SUFFIX, cargo, environment, latest_session, run
from profile_edit import limit_cpus, numbers


def dependency(root, compiler, env, public="alpha", extra=False, amount=10):
    hidden = '#[doc(hidden)]'
    prefix = "pub fn earlier() -> u32 { 42 }" if extra else ""
    text = f"""
#![allow(deprecated)]
{prefix}
mod inside {{
    #[deprecated(note="use the replacement")]
    pub fn old(x: u32) -> u32 {{ x + {amount} }}
}}
{'' if public == "alpha" else hidden}
pub mod alpha {{ pub use crate::inside::old; }}
{'' if public == "beta" else hidden}
pub mod beta {{ pub use crate::inside::old; }}
#[doc(hidden)]
pub mod entry {{ pub use crate::inside::old; }}
"""
    (root / "api.rs").write_text(text)
    run([compiler, "--crate-type=rlib", "--edition=2021", "-Cmetadata=api", "api.rs"], root, env)


def swap_parents(file, start, size):
    """Substitute two real but incorrect parent definitions in our private cache."""
    data = bytearray(file.read_bytes())
    end = start + size
    assert file.stat().st_nlink == 1 and 0 < start < end <= len(data)
    pos = start

    def varint():
        nonlocal pos
        value = 0
        for shift in range(0, 64, 7):
            byte = data[pos]
            pos += 1
            value |= (byte & 127) << shift
            if byte < 128:
                return value
        raise ValueError("bad varint in rustc query entry")

    varint()  # rustc's serialized dep-node index
    groups = varint()
    assert 1 < groups <= 1024
    first = pos
    second = None
    for _ in range(groups):
        assert pos + 24 < end
        if second is None and data[pos:pos+16] != data[first:first+16]:
            second = pos
        pos += 24  # DefPathHash and StableCrateId
        length = varint()
        assert 0 < length <= 16384
        pos += 8 * length
    assert second is not None and pos < end
    body = pos - start
    assert varint() == body and pos == end
    data[first:first+16], data[second:second+16] = data[second:second+16], data[first:first+16]
    file.write_bytes(data)


def diagnostics(log):
    return [json.loads(line) for line in log.splitlines() if line.startswith("{")]


def probe(root, driver):
    settings = environment()
    compiler = cargo(settings).with_name("rustc" + SUFFIX)
    store = root / "shared"
    inc = "target/frontend-v1/inc"
    base = ["--test", "lib.rs", "--crate-name", "paths", "--edition=2021", "--error-format=json",
            "-Cmetadata=paths", "-Ccodegen-units=4", "--extern", "api=../libapi.rlib"]
    dependency(root, compiler, settings)

    def compile_one(case, name, n, mode="1", *, share=True, peer=False, deny=False, clean=False,
                    amount=10, missing=False):
        tree = root / name
        target = tree / "target"
        target.mkdir(parents=True, exist_ok=True)
        setting = "deny" if deny else "allow" if clean else "warn"
        method = "missing" if missing else "old"
        (tree / "lib.rs").write_text(f"""
#![{setting}(deprecated)]
#[test] fn check() {{
    let value = api::entry::{method}({n});
    let want: u32 = std::env::var("EXPECTED").unwrap().parse().unwrap();
    assert_eq!(value, want);
    assert_eq!(env!("TAG"), std::env::var("TAG").unwrap());
}}
""")
        env = dict(settings, SKYFORGE_VISIBLE_PATHS=mode, SKYFORGE_TYPED_QUERIES="1",
                   SKYFORGE_BACKEND_JOBS="1", SKYFORGE_LLD_JOBS="1", CARGO_PRIMARY_PACKAGE="1",
                   CARGO_CRATE_NAME="paths", TAG=f"{name}-{n}", EXPECTED=str(n + amount))
        if mode == "auto":
            env.pop("SKYFORGE_VISIBLE_PATHS")
        if share:
            env.update(SKYFORGE_SESSION_DRIVER="1", SKYFORGE_FRONTEND_DIR=str(store))
        exe = compiler if mode == "stock" else driver
        valid = not deny and not missing
        binary = target / ("paths" + SUFFIX)
        binary.unlink(missing_ok=True)
        _, log = run([exe, *base, "-Cincremental=" + inc, "--out-dir", "target"], tree, env, valid)
        # A clean, independent stock build checks both formatting and lint levels.
        _, stock = run([compiler, *base, "--emit=metadata", "--out-dir", "target"], tree, env, valid)
        assert ("semantic restored=1" in log) == peer, log[-2600:]
        actual = diagnostics(log)
        expected = diagnostics(stock)
        assert actual == expected, (actual, expected)
        warnings = [
            msg["message"] for msg in actual if (msg.get("code") or {}).get("code") == "deprecated"]
        assert len(warnings) == int(not clean and not missing), actual
        if missing:
            assert "E0425" in log, log
        fields = {key: sum(numbers(log, "path_" + key))
                  for key in ("restored", "audited", "entries", "lookup_us", "total_us",
                              "bytes", "save_us", "forwarded", "offset", "mismatch")}
        if valid:
            run([binary, "--test-threads=1"], tree, env, required_stdout="test result: ok. 1 passed")
            unit, = (tree / inc).glob("paths-*")
            fields["query_bytes"] = (latest_session(unit) / "query-cache.bin").stat().st_size
        else:
            assert not binary.exists()
        print(json.dumps(dict(case=case, mode=mode, peer=peer, valid=valid, warning=warnings, **fields)),
              flush=True)
        return fields, warnings

    seed, before = compile_one("seed", "producer", 1, "auto")
    assert seed["bytes"] and not seed["restored"]
    baseline = {p: hashlib.sha256(p.read_bytes()).digest() for p in store.rglob("*") if p.is_file()}
    assert sorted(p.name for p in baseline) == ["dep-graph.bin", "query-cache.bin"]
    audit, _ = compile_one("audit", "audit", 2, "audit", peer=True)
    match, _ = compile_one("peer", "alternate", 3, "auto", peer=True)
    assert audit["audited"] == match["restored"] == 1
    warm, _ = compile_one("warm", "alternate", 4, "auto")
    assert warm["restored"] == warm["forwarded"] == 1
    denied, _ = compile_one("error", "alternate", 5, deny=True)
    assert denied["restored"] == 1
    compile_one("recovery", "alternate", 6)
    compile_one("missing", "alternate", 7, missing=True)
    dependency(root, compiler, settings, extra=True, amount=20)
    compile_one("reordered", "alternate", 8, "audit", amount=20)
    dependency(root, compiler, settings, "beta", True, 30)
    changed, after = compile_one("reexport", "alternate", 9, amount=30)
    assert before != after and changed["restored"] == changed["forwarded"] == 0
    compile_one("different_dependency", "fork", 10, "audit", peer=True, amount=30)
    silent, _ = compile_one("allowed", "silent", 11, "auto", clean=True, amount=30, peer=True)
    assert not silent["entries"] and not silent["bytes"]
    disabled, _ = compile_one("disabled", "alternate", 11, "0", amount=30)
    assert not disabled["entries"] and not disabled["bytes"]
    assert baseline == {p: hashlib.sha256(p.read_bytes()).digest() for p in store.rglob("*") if p.is_file()}
    private, _ = compile_one("plain", "plain", 12, amount=30, share=False)
    unit, = (root / "plain" / inc).glob("paths-*")
    swap_parents(latest_session(unit) / "query-cache.bin", private["offset"], private["bytes"])
    rejected, _ = compile_one("mismatch", "plain", 13, amount=30, share=False)
    assert rejected["mismatch"] == 1 and not rejected["restored"] and not rejected["forwarded"]
    repaired, _ = compile_one("repaired", "plain", 14, amount=30, share=False)
    assert repaired["restored"] == 1 and not repaired["mismatch"]
    compile_one("stock", "plain", 15, "stock", amount=30, share=False)
    after_stock, _ = compile_one("after_stock", "plain", 16, amount=30, share=False)
    assert not after_stock["restored"] and after_stock["bytes"]


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--driver", type=Path, default=FOLDER / ("skyforge-rustc" + SUFFIX))
    parser.add_argument("--cpus", type=int, nargs="+")
    args = parser.parse_args()
    limit_cpus(args.cpus)
    with tempfile.TemporaryDirectory() as tmp:
        probe(Path(tmp), args.driver.resolve(strict=True))
