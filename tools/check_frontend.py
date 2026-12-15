"""Check the isolated Windows compiler against pinned rustc in one incremental history."""
import json
import subprocess

import benchmark
from build_experiment import DEST
from rustc import STABLE


def _compile(work, env, feature, mode, flags, *, lazy=False):
    compiler = "rustc" if mode == "stock" else DEST / "skyforge-rustc.exe"
    child = dict(env, SKYFORGE_TRACE="1")
    if mode not in ("stock", "control"):
        names = ("parser", "expansion", "bridge", "decoded") if feature == "combined" else (feature,)
        for name in names:
            child[f"SKYFORGE_{name.upper()}"] = "cursor" if (name, mode) == ("parser", "both") else mode
        if lazy:
            child["SKYFORGE_PARSER"] = "lazy" if mode == "both" else "lazy-verify"
    return subprocess.run([compiler, "case.rs", "--edition=2021", "--test", "-Cincremental=cache",
                           "--error-format=json", *flags], cwd=work, env=child, capture_output=True,
                          encoding="utf-8", errors="replace")


def _check(work, env, feature, mode, flags, expected):
    result = _compile(work, env, feature, mode, flags)
    if result.returncode:
        raise RuntimeError(f"{feature} {mode}: {result.stderr[-2000:]}")
    output = subprocess.check_output([work / "case.exe", "--exact", "check"], cwd=work,
                                     env=dict(env, EXPECTED=str(expected)), text=True)
    if "1 passed" not in output:
        raise RuntimeError(f"missing runtime check: {output}")
    rows = [s.split()[2:] for s in result.stderr.splitlines()
            if s.startswith(f"skyforge: measurements {feature}_")]
    if len(rows) != int(mode not in ("stock", "control")):
        raise RuntimeError(f"unexpected {feature} trace for {mode}: {rows}")
    if not rows:
        return {}
    fields = dict(field.split("=") for field in rows[0])
    return {k.removeprefix(feature + "_"): int(v) for k, v in fields.items()}


def _reject(work, env, feature, flags, code):
    # Compare the actual diagnostic, including the source locations rustc reported.
    for mode in ("stock", "verify", "both"):
        result = _compile(work, env, feature, mode, flags)
        records = (json.loads(s) for s in result.stderr.splitlines() if s.startswith("{"))
        errors = [d["rendered"] for d in records if d.get("level") == "error" and d.get("code")]
        if result.returncode != 1 or not any(code in message for message in errors):
            raise RuntimeError(f"expected {code} from {feature} {mode}: {result.stderr[-1600:]}")
        if mode == "stock":
            reference = errors
        elif errors != reference:
            raise RuntimeError(f"{feature} {mode} changed diagnostics: {reference} vs {errors}")


def test_bridge(root):
    """Force both span overflow and eviction of live, aliased stream handles."""
    work = root / "bridge"
    work.mkdir()
    env = benchmark.environment(STABLE)
    (work / "probe.rs").write_text("""
extern crate proc_macro;
use proc_macro::{Literal, TokenStream, TokenTree};

#[proc_macro]
pub fn sum(input: TokenStream) -> TokenStream {
    // More than four simultaneous handles. Mutate a clone after its source spills.
    let parts: Vec<TokenStream> = (1..=9).map(|i| i.to_string().parse().unwrap()).collect();
    let mut pair = parts[2].clone();
    pair.extend(["+".parse().unwrap(), parts[4].clone()]);
    for (i, part) in parts.iter().enumerate() {
        assert_eq!(part.to_string(), (i + 1).to_string());
    }
    let tokens: Vec<_> = input.into_iter().collect();
    for i in [0usize, 2040, 2063] {
        let span = tokens[i].span();
        assert_eq!(span.source_text().unwrap(), i.to_string());
        assert_eq!(span.line(), i + 2);
    }
    let edit = std::fs::read_to_string("edit.in").unwrap();
    if edit == "bad" {
        let mut bad = Literal::string("wrong");
        bad.set_span(tokens[2063].span());
        return TokenTree::Literal(bad).into();
    }
    let mut result: TokenStream = edit.parse().unwrap();
    for part in parts.into_iter().chain([pair]) {
        result.extend(["+".parse().unwrap(), part]);
    }
    result
}
""", encoding="ascii")
    subprocess.run(["rustc", "probe.rs", "--edition=2021", "--crate-type=proc-macro"],
                   cwd=work, env=env, check=True)
    flags = ["--extern", "probe=probe.dll"]
    numbers = "\n".join(map(str, range(2064)))
    (work / "case.rs").write_text("const N: i32 = probe::sum!(\n" + numbers + """
);
#[test]
fn check() { assert_eq!(N.to_string(), std::env::var("EXPECTED").unwrap()); }
""", encoding="ascii")
    # Only the macro's file input changes. A stale expansion fails the executable check.
    for mode, value in (("stock", 1), ("control", 3), ("verify", 4), ("spans", 5),
                        ("streams", 6), ("both", 7), ("both", None), ("both", 1), ("stock", 7)):
        (work / "edit.in").write_text("bad" if value is None else str(value), encoding="ascii")
        if value is None:
            _reject(work, env, "bridge", flags, "E0308")
            continue
        row = _check(work, env, "bridge", mode, flags, value + 53)
        if row:
            spans, streams = row["spans"], row["streams"]
            reads, hits = row["span_reads"], row["stream_hits"]
            span_ok = (spans, reads) == (0, 0) if mode == "streams" else spans >= 2048 and reads >= 2
            stream_ok = (streams, hits) == (0, 0) if mode == "spans" else streams >= 9 and hits > 0
            checked = reads + hits if mode == "verify" else 0
            if (not span_ok or not stream_ok or row["checked"] != checked
                    or row["runs"] < 1 or spans > 2048 * row["runs"]):
                raise RuntimeError(f"missing bridge coverage for {mode}: {row}")
    print("Verified macro input changes, spilled spans, aliased streams and diagnostics")


def test_decoded(root):
    """Open a dependency twice and change which same-named transitive crate it uses."""
    work = root / "decoded"
    work.mkdir()
    (work / "deps").mkdir()
    env = benchmark.environment(STABLE)
    (work / "leaf.rs").write_text("""
pub struct Number(pub i32);
pub fn make(x: i32) -> Number { Number(x + include!("offset.in")) }
#[macro_export]
macro_rules! forward {
    () => { #[inline] pub fn forwarded(x: i32) -> $crate::Number { $crate::make(x + 1) } }
}
""", encoding="ascii")
    (work / "facade.rs").write_text("""
pub use base::{Number, make};
base::forward!();
""", encoding="ascii")
    case = """
extern crate first;
extern crate second;
#[test]
fn check() {
    let n: second::Number = first::forwarded(3);
    assert_eq!(n.0, second::make(4).0);
    assert_eq!(n.0.to_string(), std::env::var("EXPECTED").unwrap());
}
"""
    (work / "case.rs").write_text(case, encoding="ascii")
    aliases = ["--extern", "first=libfacade.rlib", "--extern", "second=libfacade.rlib"]
    flags = [*aliases, "-Ldependency=deps"]
    lib = ["rustc", "--edition=2021", "--crate-type=rlib"]
    for version, offset, modes in (("one", 3, ("stock", "verify", "roots")),
                                   ("two", 9, ("both", "spans", "verify", "control", "stock"))):
        (work / "offset.in").write_text(str(offset), encoding="ascii")
        subprocess.run([*lib, "leaf.rs", "--out-dir", "deps", f"-Cmetadata={version}",
                        f"-Cextra-filename=-{version}"], cwd=work, env=env, check=True)
        subprocess.run([*lib, "facade.rs", "--extern", f"base=deps/libleaf-{version}.rlib"],
                       cwd=work, env=env, check=True)
        for mode in modes:
            row = _check(work, env, "decoded", mode, flags, 4 + offset)
            if row:
                roots, tables, spans = row["roots"], row["tables"], row["spans"]
                counts = (roots, tables, row["filenames"])
                root_ok = not any(counts) if mode == "spans" else min(counts) > 0
                span_ok = spans == 0 if mode == "roots" else spans > 0
                verified = roots + tables + spans if mode == "verify" else 0
                if not root_ok or not span_ok or row["verified"] != verified:
                    raise RuntimeError(f"missing metadata coverage for {mode}: {row}")
    _reject(work, env, "decoded", aliases, "E0463")
    (work / "case.rs").write_text(case.replace("make(4)", 'make("wrong")'), encoding="ascii")
    _reject(work, env, "decoded", flags, "E0308")
    (work / "case.rs").write_text(case, encoding="ascii")
    _check(work, env, "decoded", "stock", flags, 13)
    print("Verified duplicate crate aliases, versioned dependencies, foreign spans and diagnostics")


def test_capacity(root):
    from scaling import TABLE_FIELDS, check_tables, measurement

    work = root / "capacity"
    work.mkdir()
    env = benchmark.environment(STABLE)
    src = work / "case.rs"
    # Exercise a root fragment large enough to trigger real reservations,
    # closures, patterns, path resolution and nested macro expansion.
    body = """
#![allow(dead_code)]
mod nested { pub fn value() -> usize { 7 } }
macro_rules! read { () => { nested::value() }; }
"""
    body += "".join(f"""
fn f{i}(input: Option<usize>) -> usize {{
    let offset = input.map(|x| x + {i});
    match offset {{ Some(n) => n + nested::value(), None => read!() }}
}}
""" for i in range(700))
    test = """
#[test]
fn check() {
    assert_eq!(f0(None), 7);
    assert_eq!(f699(Some(ARG)), std::env::var("EXPECTED").unwrap().parse::<usize>().unwrap());
}
"""
    flags = ["-Cdebuginfo=0"]
    for n, mode in enumerate(("stock", "measure", "partial", "all", "large", "control", "stock")):
        src.write_text(body + test.replace("ARG", str(n)), encoding="utf-8")
        result = _compile(work, env, "capacity", mode, flags)
        if result.returncode:
            raise RuntimeError(f"capacity {mode}: {result.stderr[-1600:]}")
        sample = measurement(result.stderr, *TABLE_FIELDS["capacity"])
        if mode in ("stock", "control"):
            if sample is not None:
                raise RuntimeError("unexpected allocation experiment")
        else:
            check_tables("capacity", [sample], 1, mode)
            if (sample["partial_entries"] < 700 or (mode != "measure" and not sample["partial_hint"])
                    or (mode in ("all", "large") and not sample["owner_hint"])):
                raise RuntimeError(f"missing active resolver table: {sample}")
        output = subprocess.check_output([work / "case.exe", "--exact", "check"], cwd=work,
                                         env=dict(env, EXPECTED=str(n + 706)), text=True)
        if "1 passed" not in output:
            raise RuntimeError(output)
    src.write_text(body + test.replace("ARG", "unresolved"), encoding="utf-8")
    for mode in ("stock", "partial", "all", "large"):
        result = _compile(work, env, "capacity", mode, flags)
        records = (json.loads(s) for s in result.stderr.splitlines() if s.startswith("{"))
        errors = [d["rendered"] for d in records if d.get("level") == "error"]
        if mode == "stock":
            reference = errors
        if result.returncode != 1 or errors != reference or not any("E0425" in e for e in errors):
            raise RuntimeError(f"capacity diagnostic mismatch, {mode}: {errors}")
    print("Verified pre-sized resolver tables, edits, compiler interchange and missing-name diagnostics")


def test_combined(root, *, lazy=False):
    """Exercise the two-input attribute bridge and recovery with all frontend patches on."""
    work = root / "combined"
    work.mkdir()
    env = benchmark.environment(STABLE)
    (work / "stamp.rs").write_text("""
extern crate proc_macro;
use proc_macro::{Delimiter, Group, TokenStream, TokenTree};
use std::io::Write;

#[proc_macro_attribute]
pub fn stamp(attr: TokenStream, item: TokenStream) -> TokenStream {
    let name = attr.to_string();
    let copies: Vec<_> = (0..5).map(|_| (attr.clone(), item.clone())).collect();
    let mut changed = copies[0].1.clone();
    changed.extend([attr.clone()]);
    for (a, b) in copies {
        assert_eq!(a.into_iter().next().unwrap().span().source_text().unwrap(), name);
        assert_eq!(b.to_string(), item.to_string());
        assert_ne!(b.to_string(), changed.to_string());
    }
    let mut log = std::fs::OpenOptions::new().append(true).open("calls").unwrap();
    writeln!(log, "{name}").unwrap();
    if name == "First" && std::fs::read_to_string("mode").unwrap() == "panic" {
        panic!("intentional first failure");
    }
    let derived = format!("#[derive(Clone, Debug, PartialEq)] struct {name}(u8, #[cfg(any())] Gone);");
    let group = TokenTree::Group(Group::new(Delimiter::None, item));
    [TokenStream::new(), derived.parse().unwrap(), group.into()].into_iter().collect()
}
""", encoding="ascii")
    subprocess.run(["rustc", "stamp.rs", "--edition=2021", "--crate-type=proc-macro"],
                   cwd=work, env=env, check=True)
    (work / "case.rs").write_text("mod loaded;\n", encoding="ascii")
    (work / "loaded.rs").write_text("""
macro_rules! bind { ($s:stmt) => { $s } }
#[stamp::stamp(First)]
/// Preserve this comment through the macro round trip.
fn first() -> u8 {
    let xs: Vec<Vec<u8>>=vec![vec![leaf::add(include!(concat!("value", ".in")))]];
    bind!(let y = xs[0][0]);
    y
}
#[stamp::stamp(Second)]
fn second() -> (&'static str, u32) { leaf::ORIGIN }
#[test]
fn check() {
    let n: u8 = std::env::var("EXPECTED").unwrap().parse().unwrap();
    assert_eq!(First(first()), First(n).clone());
    assert_eq!(second().0, "leaf.rs");
    assert_eq!(Second(second().1 as u8), Second(n));
}
""", encoding="ascii")
    flags = ["--extern", "stamp=stamp.dll", "--extern", "leaf=libleaf.rlib"]
    for n, case in ((1, "ok"), (1, "panic"), (3, "type"), (3, "ok")):
        if (n, case) in ((1, "ok"), (3, "type")):
            # Move a foreign span in both bytes and lines, including CRLF normalization.
            leaf = "// λ\r\n" * n + 'pub const ORIGIN: (&str, u32) = (file!(), line!());\r\n'
            leaf += "pub fn add(x: u8) -> u8 { x + 1 }\r\n"
            (work / "leaf.rs").write_bytes(leaf.encode())
            subprocess.run(["rustc", "leaf.rs", "--edition=2021", "--crate-type=rlib"],
                           cwd=work, env=env, check=True)
        (work / "mode").write_text(case, encoding="ascii")
        (work / "value.in").write_text('"bad"' if case == "type" else str(n), encoding="ascii")
        for mode in ("stock", "verify", "both"):
            (work / "calls").write_text("", encoding="ascii")
            result = _compile(work, env, "combined", mode, flags, lazy=lazy)
            calls = (work / "calls").read_text(encoding="ascii").splitlines()
            if calls != ["First", "Second"] or result.returncode != int(case != "ok"):
                raise RuntimeError(f"combined {case} {mode}, calls {calls}: {result.stderr[-1800:]}")
            if case != "ok":
                records = (json.loads(s) for s in result.stderr.splitlines() if s.startswith("{"))
                errors = [d["rendered"] for d in records if d.get("level") == "error"]
                expected = "E0308" if case == "type" else "intentional first failure"
                if mode == "stock":
                    reference = errors
                if errors != reference or not any(expected in message for message in errors):
                    raise RuntimeError(f"combined {case} {mode}: {reference} vs {errors}")
                continue
            if mode != "stock":
                counts = dict(pair.split("=") for s in result.stderr.splitlines()
                              if s.startswith("skyforge: measurements ") for pair in s.split()[2:])
                required = ("cursor_verified", "expansion_checked", "token_checked", "bridge_checked",
                            "decoded_verified") if mode == "verify" else (
                    "cursor_avoided", "expansion_saved", "token_streams", "bridge_stream_hits", "decoded_roots")
                if not all(int(counts.get(k, 0)) > 0 for k in required):
                    raise RuntimeError(f"missing combined {mode} coverage: {counts}")
                if lazy and not int(counts.get("lazy_verified" if mode == "verify" else "lazy_avoided", 0)):
                    raise RuntimeError(f"no combined deferred snapshots in {mode}")
            output = subprocess.check_output([work / "case.exe", "--exact", "loaded::check"],
                                             cwd=work, env=dict(env, EXPECTED=str(n + 1)), text=True)
            if "1 passed" not in output:
                raise RuntimeError(f"missing combined runtime check: {output}")
    print("Verified combined parser, expansion, bridge and metadata behavior across failures")
