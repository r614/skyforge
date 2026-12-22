"""Exercise the prepared integer helpers with an ordinary, unmodified rustc consumer."""
import argparse
import json
import subprocess
from pathlib import Path
import tempfile

from check_persistent import FOLDER, SUFFIX, cargo, environment, products, run
from profile_edit import limit_cpus, numbers

HASH = "-Cmetadata=0123456789abcdef"
MARKER = "-Cmetadata=skyforge_scalar_v2"
COMMON = ["--edition=2021", "-Ccodegen-units=8", "-Copt-level=3"]
API = r"""
#![deny(warnings)]
#![no_std]
pub fn calculate<T>(x: u32, y: u32) -> u32 { x OP y }
pub fn signed<T>(x: i32, y: i32) -> i32 { x OP y }
pub struct Bytes;
impl Bytes {
    #[cfg_attr(feature="special", inline(always))]
    pub fn sample<T>(x: u8, y: u8) -> usize {
        let a = x as usize;
        let b = y as usize;
        let offset = (a OP b) % 3;
        offset
    }
}
"""
CONSUMER = r"""
fn main() {
    let op = std::env::args().nth(1).unwrap();
    macro_rules! expected {
        ($x:expr, $y:expr) => { match op.as_str() {
            "+" => $x.wrapping_add($y),
            "-" => $x.wrapping_sub($y),
            "*" => $x.wrapping_mul($y),
            "^" => $x ^ $y,
            "|" => $x | $y,
            "&" => $x & $y,
            _ => unreachable!(),
        } };
    }
    for a in [0, 1, 53, 255, 65536, u32::MAX, i32::MIN as u32] {
        for b in [0, 1, 52, 255, 65537, u32::MAX, i32::MAX as u32] {
            let x = std::hint::black_box(a);
            let y = std::hint::black_box(b);
            assert_eq!(api::calculate::<u32>(x,y), expected!(x,y));
            assert_eq!(api::calculate::<i64>(x,y), expected!(x,y));
            let (s, t) = (x as i32, y as i32);
            assert_eq!(api::signed::<i64>(s,t), expected!(s,t));
            let (a, b) = (x as u8, y as u8);
            let (p, q) = (a as usize, b as usize);
            assert_eq!(api::Bytes::sample::<()>(a,b), expected!(p,q) % 3);
        }
    }
}
"""
# Same syntactic type hint, different Rust operation. The custom ^ is observable.
OVERLOAD = r"""
#![allow(non_camel_case_types)]
#![no_std]
pub struct Word(pub u16);
type usize = Word;
impl core::ops::BitXor for Word {
    type Output = Word;
    fn bitxor(self, other: Word) -> Self { Word(self.0.wrapping_sub(other.0)) }
}
pub fn custom<T>(a: usize, b: usize) -> usize { a ^ b }
pub fn divide<T>(a: u32, b: u32) -> u32 { a / b }
pub const fn constant<T>(a: u32, b: u32) -> u32 { a ^ b }
#[track_caller] pub fn caller<T>(a: u32, b: u32) -> u32 { a ^ b }
#[inline(always)] pub fn always<T>(a: u32, b: u32) -> u32 { a ^ b }
pub fn float<T>(a: f32, b: f32) -> f32 { a + b }
pub fn plain(a: u32, b: u32) -> u32 { a + b }
"""


# Vary two masks in one block independently. A match on type and opcode
# alone could substitute the wrong constant. Keep the stock consumer unchanged.
THRESHOLDS = r"""
#![no_std]
#![deny(warnings)]
pub fn masks<T>(x: u32) -> (u32, u32) {
    let a = x ^ 0xAAAAu32;
    let b = x ^ 0xBBBBu32;
    (a, b)
}
pub fn check<T>(x: i32) -> bool { x CMP 1_234 }
pub fn compare<T>(x: u32, y: u32) -> bool { x CMP y }
"""
VERIFY_MASKS = r"""
fn main() {
    let mut args = std::env::args().skip(1);
    let a: u32 = args.next().unwrap().parse().unwrap();
    let b: u32 = args.next().unwrap().parse().unwrap();
    let k: i32 = args.next().unwrap().parse().unwrap();
    let op = args.next().unwrap();
    macro_rules! test {
        ($x:expr, $y:expr) => { match op.as_str() {
            "<" => $x < $y, ">" => $x > $y, "<=" => $x <= $y,
            ">=" => $x >= $y, "==" => $x == $y, "!=" => $x != $y,
            _ => unreachable!()
        } };
    }
    for i in [i32::MIN, -1, 0, 1, k - 1, k, k + 1, i32::MAX] {
        let x = std::hint::black_box(i);
        let y = x as u32;
        assert_eq!(api::masks::<u8>(y), (y ^ a, y ^ b));
        assert_eq!(api::masks::<()>(y), (y ^ a, y ^ b));
        assert_eq!(api::check::<()>(x), test!(x, k));
        assert_eq!(api::compare::<()>(y, k as u32), test!(y, k as u32));
    }
}
"""


def masks(tree, source, command, consume, env):
    (tree / "consumer.rs").write_text(VERIFY_MASKS)
    old = {}
    # Keep source width fixed for six operators and a reversion.
    # Then remove padding and edit a constant across a digit boundary.
    for index, spelling in enumerate(("< ", "> ", "<=", ">=", "==", "!=", "< ", "<", "<")):
        op = spelling.strip()
        i = index % 6 if index < 7 else 0
        a, b, limit = 0xAAAA + i, 0xBBBB - 2 * i, 1234 + i
        if index == 8:
            limit = 10000
        source.write_text(THRESHOLDS.replace("CMP", spelling).replace("AAAA", f"{a:04X}")
                          .replace("BBBB", f"{b:04X}").replace("1_234", f"{limit:_}"))
        _, log = run(command, tree, env)
        count = sum(numbers(log, "factored"))
        # The trace only counts providers that rustc actually executed.
        # The mask function is unchanged in the last two revisions.
        assert (count == 4 if index < 7 else count <= 2), (op, count, log[-1500:])
        # Inspect the actual optimized bodies too, including cached queries.
        mir = (tree / "api.mir").read_text()
        calls = mir.count("::__skyforge_scalar(copy ")
        assert calls == 4, (op, count, calls)
        run(consume, tree, env)
        run([tree / ("consumer" + SUFFIX), str(a), str(b), str(limit), op], tree, env)
        unit, = (tree / "consumer-inc").glob("consumer-*")
        native = {k: v for k, v in products(unit).items() if k.endswith(".o")}
        kept = sum(old.get(k) == v for k, v in native.items())
        assert native
        if 0 < index < 7:
            assert kept == len(native), (op, kept, len(native))
        print(json.dumps(dict(comparison=op, revision=index, masks=[a, b], threshold=limit, factored=count, calls=calls,
                              objects=len(native), retained=kept, verified_limits=8)), flush=True)
        old = native


def check(tree, driver, compiler, env):
    source = tree / "api.rs"
    (tree / "consumer.rs").write_text(CONSUMER)
    old = {}
    base = [driver, "api.rs", "--crate-type=rlib", *COMMON, "-Cincremental=lib-inc", "--emit=mir,link"]
    command = [*base, MARKER, HASH]
    consume = [compiler, "consumer.rs", *COMMON, "-Cincremental=consumer-inc", "--extern", "api=libapi.rlib"]
    for i, op in enumerate("+^|-&*+"):
        source.write_text(API.replace("OP", op))
        _, log = run(command, tree, env)
        count = sum(numbers(log, "factored"))
        assert count == 3, log[-1800:]
        run(consume, tree, env)
        run([tree / ("consumer" + SUFFIX), op], tree, env)
        unit, = (tree / "consumer-inc").glob("consumer-*")
        native = {k: v for k, v in products(unit).items() if k.endswith(".o")}
        kept = sum(old.get(k) == v for k, v in native.items())
        assert native and (not i or kept == len(native)), (op, kept, len(native))
        print(json.dumps(dict(operator=op, factored=count, objects=len(native), retained=kept,
                              verified_pairs=49)), flush=True)
        old = native

    masks(tree, source, command, consume, env)

    def control(name, flags, expected):
        _, log = run([*base, *flags], tree, env)
        factored = sum(numbers(log, "factored"))
        assert factored == expected, (name, factored, log[-1300:])
        print(json.dumps(dict(control=name, factored=factored)), flush=True)

    source.write_text(API.replace("OP", "^"))
    control("ordinary", [HASH], 0)
    control("old_marker", ["-Cmetadata=skyforge_scalar_v1", HASH], 0)
    control("extra_metadata", [MARKER, HASH, "-Cmetadata=more"], 0)
    control("checked", [MARKER, HASH, "-Coverflow-checks=yes"], 0)
    control("debug", [MARKER, HASH, "-Cdebuginfo=2"], 0)
    control("active_attribute", [MARKER, HASH, '--cfg=feature="special"'], 2)
    source.write_text("pub fn removed<#[cfg(any())] T>(x:u32, y:u32) -> u32 { x ^ y }")
    control("removed_generic", [MARKER, HASH], 0)
    source.write_text("""
        #![allow(overflowing_literals, unused_comparisons)]
        pub fn truncated<T>(x: u8) -> u8 { x ^ 257 }
        pub fn endpoint<T>(x: u8) -> bool { x <= 255 }
        pub fn zero<T>(x: u32) -> bool { x >= 0 }
        pub fn bad_hint<T>(x: u8) -> (u8, u64) {
            let a = x ^ 3;
            let x = u64::from(x);
            (a, x ^ 31)
        }
    """)
    control("invalid_or_shadowed", [MARKER, HASH], 1)
    source.write_text(OVERLOAD)
    control("overload", [MARKER, HASH], 0)
    (tree / "consumer.rs").write_text(
        'fn main() { assert_eq!(api::custom::<()>(api::Word(7), api::Word(3)).0, 4); }')
    run(consume, tree, env)
    run([tree / ("consumer" + SUFFIX)], tree, env)

    # Two calls in the same basic block exercise reverse-order splitting.
    source.write_text("""
        #![deny(warnings)]
        pub fn pair<T>(a: u64, b: u64, c: u64, d: u64) -> u64 {
            let x = a ^ b;
            let y = c | d;
            x.wrapping_sub(y).rotate_left(3)
        }
    """)
    control("multi", [MARKER, HASH], 2)
    (tree / "consumer.rs").write_text("""
        fn main() {
            for a in 0..256u64 {
                assert_eq!(api::pair::<()>(a, 9, a, 2), (a ^ 9).wrapping_sub(a | 2).rotate_left(3));
            }
        }
    """)
    run(consume, tree, env)
    run([tree / ("consumer" + SUFFIX)], tree, env)

    for name, expr, code in [
        ("types", "let a:u32=0; let b:u32=1; let _:bool=a ^ b;", "E0308"),
        ("overflow", "let x:u8=255; let y:u8=1; let _ = x + y;", "overflow"),
        ("division", "let x:u32=2; let y:u32=2; let _ = 1 / (x ^ y);", "divide"),
    ]:
        source.write_text("#![deny(arithmetic_overflow, unconditional_panic)]\npub fn failing<T>() {" + expr + "}")
        for exe, flags in [(compiler, [HASH]), (driver, [MARKER, HASH])]:
            _, log = run([exe, *base[1:], *flags], tree, env, success=False)
            assert code in log and "internal compiler error" not in log, log[-1500:]
        print(json.dumps(dict(diagnostic=name, checked=True)), flush=True)


# Measure the path with unchanged formatting, then force the edited branch
# every time. Black-box both input and output. Process startup and the
# independent output oracle are outside the Rust timer.
RUNTIME = r"""
use std::{hint::black_box, time::Instant};
fn main() {
    let mut buf = itoa::Buffer::new();
    assert_eq!(buf.format(54123789u64), "412378");
    assert_eq!(buf.format(63085124u64), "fixed");
    for n in 0..1024u64 { assert_eq!(buf.format(n), n.to_string()); }
    for hit in [false, true] {
        let mut checksum = 0u64;
        let start = Instant::now();
        for i in 0..524288u64 {
            let n = if hit { 54123789 } else { i.wrapping_mul(73816092567359643) };
            let text = black_box(buf.format(black_box(n)));
            checksum += text.len() as u64 + text.as_bytes()[0] as u64;
        }
        let ns = start.elapsed().as_nanos();
        println!("{ns} {checksum}");
    }
}
"""


def runtime(tree, fixture, driver, compiler, env):
    from check_persistent import itoa
    tree.mkdir()
    itoa(tree, fixture, logic=True)(1)
    (tree / "time.rs").write_text(RUNTIME)
    builds = {}
    for mode in ("ordinary", "scalar"):
        dest = tree / mode
        dest.mkdir()
        _, log = run([driver, "../src/lib.rs", "--crate-name=itoa", "--crate-type=rlib",
                      "--edition=2018", "-Copt-level=3", "-Cincremental=lib-inc",
                      *([MARKER] if mode == "scalar" else []), HASH], dest, env)
        assert sum(numbers(log, "factored")) == int(mode == "scalar"), log[-1400:]
        run([compiler, "../time.rs", "--edition=2021", "--extern", "itoa=libitoa.rlib",
             "-Copt-level=3", "-Cincremental=app-inc"], dest, env)
        builds[mode] = dest / ("time" + SUFFIX)
    expected = None
    for step in range(9):
        for mode in (builds if step % 2 else reversed(builds)):
            raw = subprocess.check_output([builds[mode]], cwd=tree, env=env, timeout=10, text=True)
            (regular, first), (edited, second) = [map(int, line.split()) for line in raw.splitlines()]
            if expected is None:
                expected = first, second
            assert (first, second) == expected
            if step:
                print(json.dumps(dict(mode=mode, step=step, calls=524288, regular_ns=regular,
                                      edited_ns=edited, image=builds[mode].stat().st_size)))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--driver", type=Path, default=FOLDER / ("skyforge-rustc" + SUFFIX))
    parser.add_argument("--cpus", type=int, nargs="+")
    parser.add_argument("--itoa", type=Path, help="time the ordinary and edited paths in a disposable itoa copy")
    args = parser.parse_args()
    limit_cpus(args.cpus)
    settings = dict(environment(), SKYFORGE_BACKEND_JOBS="1", SKYFORGE_SESSION_DRIVER="1")
    with tempfile.TemporaryDirectory() as tmp:
        driver = args.driver.resolve(strict=True)
        compiler = cargo(settings).with_name("rustc" + SUFFIX)
        check(Path(tmp), driver, compiler, settings)
        if args.itoa:
            runtime(Path(tmp) / "runtime", args.itoa.resolve(), driver, compiler, settings)
