"""Check the experimental driver patch sequence without building rustc-dev."""
import os
from pathlib import Path
import tempfile

from build_experiment import BASE_PATCHES, PATCHES, ROOT, apply_patch


def check(stage):
    src = stage / "driver/src"
    src.mkdir(parents=True)
    for path in (ROOT / "driver/src").glob("*.rs"):
        (src / path.name).write_bytes(path.read_bytes().replace(b"\r\n", b"\n"))

    # Other hunks in these same patches target rustc-dev, which is not
    # needed to catch an edit to the portable driver's patch context.
    for name in BASE_PATCHES:
        if b"diff --git a/driver/src/" in (PATCHES / f"{name}.patch").read_bytes():
            apply_patch(stage, os.environ, name, include="driver/src/*")
    main = (src / "main.rs").read_text(encoding="utf-8")
    for hook in ("lowering::prefetch", 'phases::mark("joined")', "views::policy",
                 "gate::Slot", "kept::Inputs", "stage::direct_seed"):
        if hook not in main:
            raise RuntimeError(f"missing driver hook after patching: {hook}")

    # Rotation patches apply after copying in the bitcode implementation.
    for name in ("batch.rs", "bitcode.rs"):
        (src / name).write_bytes((PATCHES / name).read_bytes().replace(b"\r\n", b"\n"))
    apply_patch(stage, os.environ, "recycle", include="driver/src/*")
    for name in ("batch.rs", "bitcode.rs"):
        if b"stage::recycle::Slot" not in (src / name).read_bytes():
            raise RuntimeError(f"missing input rotation hook in {name}")


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as tmp:
        check(Path(tmp).resolve())
