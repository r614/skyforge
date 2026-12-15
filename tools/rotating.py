"""Three changing functions in the pinned, disposable Cargo test fixture."""
from contextlib import contextmanager, ExitStack
import os
import re


SITES = ("distance", "duration", "url")
PATTERNS = ("single", "rotate", "reshape", "extract", "module", "mixed")
SPAN = "src/util/time_span.rs"
URL = "src/util/canonical_url.rs"
ORACLE = r'''let mut fields = expected.split_ascii_whitespace();
    let mut next = || u64::from_str_radix(fields.next().unwrap(), 16).unwrap();
    let (a, b, c, guards) = (next() as usize, next(), next(), next());
    assert!(fields.next().is_none());
    let distance = |limit| crate::util::edit_distance("__skyforge_probe__", "", limit);
    assert_eq!(distance(usize::MAX), Some(a));
    assert_eq!(distance(0), (guards & 1 == 0).then_some(a));
    let span = |s| crate::util::time_span::maybe_parse_time_span(s).map(|d| d.as_secs());
    assert_eq!(span("1 skyforge"), Some(b));
    assert_eq!(span("2 skyforge"), (guards & 2 == 0).then_some(2 * b));
    let path = |s: &str| {
        let url = url::Url::parse(s).unwrap();
        crate::util::CanonicalUrl::new(&url).unwrap().raw_canonicalized_url().path().to_owned()
    };
    let wanted = format!("/sf-{c:06x}");
    assert_eq!(path("https://skyforge.invalid/"), wanted);
    assert_eq!(path("http://skyforge.invalid/"), if guards & 4 == 0 { wanted.as_str() } else { "/" });'''


def site(index, trial):
    """Each worktree changes one function twice, then moves to the next."""
    return (index + (trial - 1) // 2) % len(SITES)


def module_tree(count, trial):
    """The same worktree adds a helper and then removes it one edit later."""
    if count < 1 or trial < 1:
        raise ValueError("expected a positive worktree count and edit number")
    return ((trial - 1) // 2) % count


def values(index, first, trial, reshape):
    # Compute directly so every mode gets the same input regardless of order.
    last = [0] * len(SITES)
    for step in range(max(1, trial - 5), trial + 1):
        last[site(index, step)] = step
    guards = sum((step % 2) << i for i, step in enumerate(last)) if reshape else 0
    return [f"{first + step:04x}{index:02x}" for step in last], guards


def replace(source, needle, new):
    if source.count(needle) != 1:
        raise RuntimeError(f"ambiguous Cargo edit: {needle}")
    return source.replace(needle, new)


def separate(source, name, imports, *, method=False):
    """Move the fixture's extracted helper out of its parent into a submodule."""
    indent = b"    " if method else b""
    start = b"\n" + indent + b"fn " + name + b"("
    end = b"\n" + indent + b"}\n"
    if source.count(start) != 1:
        raise RuntimeError("expected one extracted helper")
    parent, function = source.split(start)
    body, brace, tail = function.partition(end)
    if not brace:
        raise RuntimeError("missing end of extracted helper")
    call = (b"Self::" if method else b"") + name + b"("
    parent = replace(parent, call, b"implementation::" + name + b"(")
    return (parent + tail + b"\nmod implementation {\n    use super::{" + imports
            + b"};\n    pub(super) fn " + name + b"(" + body + end + b"}\n")


class File:
    """Restore only the exact bytes we put in a private regular file."""
    def __init__(self, path, original):
        self.path = path
        self.current = original
        self.write(original)

    def write(self, data):
        if self.path.resolve() != self.path or self.path.is_symlink() or not self.path.is_file():
            raise RuntimeError(f"redirected benchmark file: {self.path}")
        with self.path.open("r+b") as stream:
            if os.fstat(stream.fileno()).st_nlink != 1 or stream.read() != self.current:
                raise RuntimeError(f"unexpected benchmark edit: {self.path}")
            if data != self.current:
                stream.seek(0)
                stream.write(data)
                stream.truncate()
                self.current = data


@contextmanager
def rotation(base, tree, project, original, index, first, pattern, count=1):
    """Install the oracle once, keeping all three previous answers live."""
    if pattern == "mixed" and not 0 <= index < count:
        raise ValueError("invalid worktree index for mixed edits")
    with ExitStack() as scope:
        def tracked(name, initial):
            item = File(tree / name, initial)
            scope.callback(item.write, initial)
            return item

        path = tree / "skyforge.expected"
        if path.resolve() != path or path.is_symlink() or not path.is_file() or path.stat().st_size != 6:
            raise RuntimeError(f"expected a primed, private benchmark file: {path}")
        old = path.read_bytes()
        if not re.fullmatch(b"[0-9a-f]{6}", old):
            raise RuntimeError("expected a normally primed Cargo target")
        expected = tracked("skyforge.expected", old)
        a = tracked(project.source, replace(original, project.needle,
                    project.replacement.replace("@value", old.decode())).encode())
        span, url, tests = [(base / name).read_bytes() for name in (SPAN, URL, project.tests)]
        b, c, test = tracked(SPAN, span), tracked(URL, url), tracked(project.tests, tests)
        test.write(replace(tests, project.assertion.encode(), ORACLE.encode()))

        # Padding prevents a change of guard from shifting all later source positions.
        def stage(trial):
            (x, y, z), flags = values(index, first, trial, pattern != "rotate")
            module = pattern == "module" or (
                pattern == "mixed" and trial > 0 and module_tree(count, trial) == index)
            split = flags if module or pattern == "extract" else 0

            def guard(bit, text):
                return text if flags & bit else " " * len(text)

            probe = replace(project.replacement, "b.is_empty()", "b.is_empty()" + guard(1, " && limit > 0"))
            if split & 1:
                probe = replace(probe, project.needle, """    compare_lowercase(a, b, limit)
}

fn compare_lowercase(a: &str, b: &str, limit: usize) -> Option<usize> {
""" + project.needle)
            distance = replace(original, project.needle, probe.replace("@value", x)).encode()
            if module and split & 1:
                distance = separate(distance, b"compare_lowercase", b"cmp, mem")
            a.write(distance)

            case = '        "skyforge"' + guard(2, " if count & 1 != 0") + f' => 0x{y},\n'
            needle = '        "second" | "seconds" => 1,'
            duration = replace(span, needle.encode(), (case + needle).encode())
            if split & 2:
                duration = replace(duration, b"    let factor = match right {", b"""    time_with_unit(count, right)
}

fn time_with_unit(count: u64, right: &str) -> Option<Duration> {
    let factor = match right {""")
                if module:
                    duration = separate(duration, b"time_with_unit", b"Duration")
            b.write(duration)

            cond = 'url.host_str() == Some("skyforge.invalid")' + guard(4, ' && url.scheme() == "https"')
            probe = f'        if {cond} {{ url.set_path("/sf-{z}"); }}\n'
            needle = "        Ok(CanonicalUrl(url))"
            canonical = replace(url, needle.encode(), (probe + needle).encode())
            if split & 4:
                canonical = replace(canonical, b"        let mut url = url.clone();",
                                    b"""        Self::canonicalize(url.clone())
    }

    fn canonicalize(mut url: Url) -> CargoResult<CanonicalUrl> {""")
                if module:
                    canonical = separate(canonical, b"canonicalize", b"CanonicalUrl, CargoResult, Url", method=True)
            c.write(canonical)
            expected.write(f"{x} {y} {z} {flags:x}".encode())

        yield stage
