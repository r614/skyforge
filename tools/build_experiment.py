"""Build an isolated test driver from the pinned rustc-dev sources.

Run tools/rustc.py --stable session-setup first. No sysroot files change.
This is a local compiler experiment, excluded from the distributed bundle.
"""
import argparse
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import tomllib

import benchmark
from rustc import ROOT, STABLE
from session_bench import BIN


LINUX = sys.platform == "linux"
HOST = "x86_64-unknown-linux-gnu" if LINUX else "x86_64-pc-windows-msvc"
SUFFIX = "" if LINUX else ".exe"
REV = "20ddd01716a87c0fcf06ae4752d85a4abc15bcdf"
LLVM_BACKEND = "db5a883cf038c30af18de09151c86e295bfca022434f0f9c8f87c2d7bd005646"
METADATA_LOADER = "cb11be9978528bdd6950b7c07c61a9ad914569cc0a20281cb7a564a7bae1881b"
LINK_INPUTS = {
    "base.rs": "2243d85f293c1caaf1cc91d4d2792f28bdb6491d7ab9ebbaf22a64309f1038bf",
    "back/link.rs": "d9fd84376138d95ad87bd8e08f095dc4cb1ef62e44f9c27e2ea4ce4eb78e26ef",
    "back/linker.rs": "1bfbc4295667556ffd37fd1e89796315f01f028757ca84f6b7a0853e1488879c",
}
BITCODE_INPUTS = {
    "rustc_codegen_ssa/src/back/lto.rs": "e07616d17cc15c64971257bd9a7a0b8da7c21d3e48bbd9f80754849c092f2475",
    "rustc_codegen_ssa/src/back/write.rs": "0c494a88acb5864b7afbaca382435222fc3eea7a0121d8d5788c7b274c37afcb",
    "rustc_codegen_llvm/src/back/lto.rs": "96fb5dcfc83970f2670cbcc0d9781021799d709e5b65ebb2a450a037f094709b",
    "rustc_fs_util/src/lib.rs": "e16b3ad2da269b017f172688c6357deab3c34caa51e2c74369a9d6035fa85bea",
}
RESOLUTION_INPUTS = {
    "def_collector.rs": "101d7dd083397adb544474475f7952f74a5005337755b6d34e50b8faa527eade",
    "late.rs": "8c1dc36415c6ccd6e52353fd264121e3bad8998f8e25df1a6eb5e57eaf9ab363",
    "lib.rs": "d1e39b5d5fe11d9c82b7b4f4e5dae3ff6da617c88d98f77fe4496e9b54e1df81",
    "ident.rs": "9f8e9e2fe6d172a25746b48c60a220d2d90a0f97c510edeaa4073c18985ef40e",
    "check_unused.rs": "ba30b0c4947fa612bc9437c5cf785fa79eea5b6f28ca3832699d9a11d2393947",
}
OWNER_INPUTS = {
    "rustc_middle/src/ich.rs": "c933f7ece7fe1bfcafa94a521177d8e8b9358cc1d49fa016b6f4c75b9b8f7423",
    "rustc_middle/src/hir/mod.rs": "65f16fbda2ae9c76071a6d3d391be719a2671e62b9d01cabe2b66d21ceefb753",
    "rustc_ast_lowering/src/lib.rs": "ba63d0c70eb617dbcb21eb9438106ddbda7042f30479d41b933a472b3ed307d6",
    "rustc_data_structures/src/stable_hash.rs": "2f3dcaed121b363cfe0102b35aaf52a7579c2ed0408a4921f5c466a2f94676a1",
    "rustc_middle/src/ty/context.rs": "7b484894e3e22aedd8a9152ec10eec544ff37be9a242c346cd37473c2edc2381",
}
FRONTEND_INPUTS = {
    "compiler/rustc_expand/src/module.rs": "5ede4acb2c97155ac94162b18ef8a71c7d9d261ee5635e4a3c2676add1eee236",
    "compiler/rustc_driver_impl/src/lib.rs": "50d1d1bf05bc014f6527b0d2702159cf874b8dce5f52eebccde4c03fcc1b5e76",
    "compiler/rustc_proc_macro/Cargo.toml": "19cc449e6402762e320fe04604d045b7018854f43405c25a25afbfcd9894ee79",
    "library/proc_macro/src/lib.rs": "814abfb907cecb3db568919f4b022ada310818f023fe3699815b815088f3743d",
    "library/proc_macro/src/bridge/mod.rs": "cdcdf5e2d24471f06b59f2baa7f254c5160bc0acc25a06c535f8cb3872eeb83b",
    "library/proc_macro/src/bridge/server.rs": "1a6eb7d13e8af5b16e3fa7930e4ff2925bf861ec4b86e06df75595d01e9e8d3a",
    "library/proc_macro/src/bridge/handle.rs": "cd7e0b6c7940f7ae9baad9c463e4bc3a77dd5db29922a2e988dfeef4230d5bde",
    "compiler/rustc_metadata/src/rmeta/decoder.rs": "d708a9140ff098d567a58cf3baaf73261d7a943613204289f34854c55303f04d",
    "compiler/rustc_metadata/src/rmeta/mod.rs": "289f8afef96f4d8e48cfaa820107eacdcbf6201cecf0b6a71dd8ada98c393aed",
}
PARSER_INPUTS = {
    "rustc_parse/src/lib.rs": "1e1848276eba07a026b315fab2dc9b5a8b350ace34bec562a014bd94b0f69c3d",
    "rustc_parse/src/parser/mod.rs": "79e702b029623adb523f7fd6886c946388efff9b236c46f24c6594c08d39dc77",
    "rustc_parse/src/parser/attr.rs": "aa15ab56d200c0f261122aeda250877a84cf0f3c5a18609e9ce8b2438b64e894",
    "rustc_parse/src/parser/attr_wrapper.rs": "189cb4413a879faf8170ebd809ebf80ead01d529b604741c965000be39792aae",
    "rustc_parse/src/parser/expr.rs": "7defe1a7ca978b077df460993ca37ca720cc7a3c42f5c4389ef0c5de785fa321",
    "rustc_parse/src/parser/stmt.rs": "8873ec85cf8c48c3509787f84b826c730dee577df9953785d6e47fb11b04629e",
    "rustc_attr_parsing/src/lib.rs": "43ee955c8b47db08a1602190ee191ae1335d89634d33a73d5b6d67e1066ab353",
}
EXPANSION_INPUTS = {
    "rustc_expand/src/lib.rs": "ff89751182bfb62b8b9570362370f2b6552e82b48f487e3ab021dfaa76b8e9b5",
    "rustc_expand/src/base.rs": "7818b2203de0884b78f2c193be462c73bd42b6ab61624c082d17720f7e2b8463",
    "rustc_expand/src/expand.rs": "2cb04ff18db5c8db1026f5cb8fa2ceda75f2d09d08a90e63981d45cd1a36d4d0",
    "rustc_expand/src/placeholders.rs": "77b222acf17252138df9123f3b19ea766d1de0e5147c2a3aff0e5d5a00b29642",
    "rustc_expand/src/proc_macro_server.rs": "5e78c2f4786baf3f140d143248eb08b66e8da344900df46f60ded6d1dc16c1f0",
    "rustc_metadata/src/lib.rs": "9476ee543b1b4ecb1d18288d3f9eebb787cc88e74a242f236e7226f1f987d894",
    "rustc_metadata/src/creader.rs": "33f723fa975dac99901a431e37bbe4ec7ded453758a88374d1b8b358f0db1cde",
    "rustc_ast/src/mut_visit.rs": "b4cea63d91c4a5e8abd578104cd4d1662874363457ede143472c1aac26c9bb38",
    "rustc_ast/src/visit.rs": "db507bc9c3ffbafb167e5370f01bcae05f5e509bb0dd33a507f5067875753b89",
    "rustc_ast/src/tokenstream.rs": "49e3074818514bc97876b6a87161bebe5dabceffada4592a68b3ff7a8f3a3f47",
    "rustc_ast/src/token.rs": "c23ea560d209c8be06e774ee62ba30abbe31a1178ca6a959421d5afa02a7cde1",
    "rustc_data_structures/src/flat_map_in_place.rs": "f2948a1997f252145352c59282b4052af75e9a7b2a4b20c98fcb052573c55a13",
}
LOOKUP_INPUTS = {
    "rustc_metadata/src/rmeta/decoder.rs": "d708a9140ff098d567a58cf3baaf73261d7a943613204289f34854c55303f04d",
    "rustc_metadata/src/rmeta/decoder/cstore_impl.rs": "5b4078359be201a9a5bfcb52310eff960641f2be2bdad1d52d0acc62554f07a7",
    "rustc_middle/src/ty/context.rs": "7b484894e3e22aedd8a9152ec10eec544ff37be9a242c346cd37473c2edc2381",
}
SYSROOT_INPUTS = {
    "rustc_metadata/src/lib.rs": "9476ee543b1b4ecb1d18288d3f9eebb787cc88e74a242f236e7226f1f987d894",
    "rustc_metadata/src/creader.rs": "33f723fa975dac99901a431e37bbe4ec7ded453758a88374d1b8b358f0db1cde",
    "rustc_metadata/src/locator.rs": "3e91bea232fdf8b8b01858bb55fb923f63f8c3ea66071cfc8eda9e9cebb9d758",
    "rustc_session/src/search_paths.rs": "b35882c5f29150c62f4561d73d0ece83d53f0741d1777685a809cf45bc616f6b",
}
GRAPH_INPUTS = {
    **BITCODE_INPUTS,
    "rustc_hashes/src/lib.rs": "ecb7777ffca8e89ad7056cc864771983a3eb4384049d739fbd5b562ed2d53850",
    "rustc_serialize/src/opaque.rs": "5278a6afb931010faf6556873857a3b50247ff11fa8cf8fd6e863014970fb48a",
    "rustc_interface/src/passes.rs": "db2febfd53feed6a42a1302f2409ac3b1017d2d527e55f77e347931bd662e2aa",
    "rustc_middle/src/query/on_disk_cache.rs": "b9f2f81129e7bea487fef32fe41710896cede68c878e9bafd640f21e46c6285c",
    "rustc_incremental/src/lib.rs": "55f5fd90cbf3d24edc795584bd406d3d16a09ffe5887240d0aec35e2cfb2f6c9",
    "rustc_incremental/src/persist/save.rs": "95a5588156719d1dc53057387d9709fdbb9aa64fc19cec21f832b0b7ac07cc69",
    "rustc_incremental/src/persist/work_product.rs": "9d180f2bbaaa3e1b990ad6818db7f85c5e5694c6f64bd534e2cc1a3ddf449604",
    "rustc_data_structures/src/flock.rs": "adec3c882aa1ffb8aab1b67497b5c3355321e864b597a52ada92ffe8781d0d09",
    "rustc_incremental/src/persist/mod.rs": "da14d53d197b984b5ca30e8ab241157d8e2019d3a09d43ed666798d61709def8",
    "rustc_incremental/src/persist/file_format.rs": "8a1b82607d27b73f42880daad329cc30fea409dff241716e028b7e68cff4c60a",
    "rustc_incremental/src/persist/load.rs": "278fc1ce4fa12808fae43c26c27d3716e9878569d035a44bfbcfd269de576f7d",
    "rustc_incremental/src/persist/fs.rs": "1dc74c91eb99c0fc45c286dface74273d9bf55dbd55e0418b9f88cf68bc36773",
    "rustc_middle/src/dep_graph/serialized.rs": "db3a06862e8930f1e34734cf7dfff3436cb0884f7ebd3c9f025fde1601ac1b1b",
    "rustc_data_structures/src/memmap.rs": "4fd879fa3478d72256df6bcec9466716c33d3baf31d28b551b873fef267656cf",
}
CRATES = ("rustc_incremental", "rustc_monomorphize", "rustc_ast_lowering", "rustc_interface", "rustc_driver_impl")
PATCHES = ROOT / "patches/rustc"
BASE_PATCHES = ("compiler", "partition", "driver", "phases", "views", "gate", "kept", "release", "resolver",
                "reading", "seed", "seed_driver", "query_view")
DEST = ROOT / "target/experiment/release"


def apply_patch(stage, env, name, *, include=None):
    # The scratch tree normally sits inside Skyforge's target/. Git can
    # discover the outer repository and silently skip every path as outside
    # the current prefix, even with --no-index and exit status zero.
    isolated = dict(env, GIT_CEILING_DIRECTORIES=str(stage.parent))
    data = (PATCHES / f"{name}.patch").read_bytes().replace(b"\r\n", b"\n")
    command = ["git", "-c", "core.autocrlf=false", "apply", "--no-index"]
    if include:
        command.append(f"--include={include}")
    subprocess.run([*command, "-"], input=data, check=True, cwd=stage, env=isolated)
    if name == "partition":
        source = (stage / "rustc_monomorphize/src/partitioning.rs").read_text("utf-8")
        if not all(hook in source for hook in ("isolation::place(cx,", "isolation::reserve(cx,",
                                               "groups::prepare(cx,")):
            raise RuntimeError("missing Skyforge partition hooks in staged rustc")


def stage_variance(stage, compiler):
    """Use the pinned compiler's own constraint builder and map conversion."""
    source = compiler / "rustc_hir_analysis/src/variance"
    dest = stage / "driver/src/variance"
    dest.mkdir()
    for name in ("terms.rs", "constraints.rs"):
        shutil.copyfile(source / name, dest / name)
    original = (source / "solve.rs").read_text("utf-8")
    if original.count("    solutions_cx.solve();") != 1:
        raise RuntimeError("unexpected rustc variance solver")
    patched = original.replace("    solutions_cx.solve();", "    schedule::run(&mut solutions_cx);")
    (dest / "solve.rs").write_text(patched + '\n#[path = "schedule.rs"]\nmod schedule;\n', encoding="utf-8")
    shutil.copyfile(PATCHES / "variance.rs", dest / "schedule.rs")
    entry = (source / "mod.rs").read_text("utf-8")
    provider = entry[entry.index("pub(super) fn crate_variances("):entry.index("pub(super) fn variances_of(")]
    (dest / "mod.rs").write_text(
        "use rustc_arena::DroplessArena;\nuse rustc_middle::ty::{CrateVariancesMap, TyCtxt};\n"
        "mod terms;\nmod constraints;\nmod solve;\n" + provider, encoding="utf-8")


def patch(stage, env, *, owners=False, candidates=False, expansion=False, parser=False, frontend=False, lazy=False,
          sysroot_view=False, recycle_inputs=False, walks=False, lookups=False):
    shutil.copytree(ROOT / "driver/src", stage / "driver/src")
    (stage / "src").mkdir()
    shutil.copyfile(ROOT / "src/protocol.rs", stage / "src/protocol.rs")
    # The installed sources and the checkout may have different line endings.
    # Apply the diffs to untracked temporary copies outside the Git index.
    for path in stage.rglob("*.rs"):
        raw = path.read_bytes()
        if b"\r\n" in raw:
            path.write_bytes(raw.replace(b"\r\n", b"\n"))
    patches = list(BASE_PATCHES)
    for name in ("graph.rs", "spare.rs", "seed.rs", "window.rs", "causes.rs"):
        (stage / "rustc_incremental/src" / name).write_bytes((PATCHES / name).read_bytes().replace(b"\r\n", b"\n"))
    shutil.copyfile(PATCHES / "reading.rs", stage / "rustc_incremental/src/persist/reading.rs")
    shutil.copyfile(PATCHES / "file_view.rs", stage / "rustc_incremental/src/persist/file_view.rs")
    shutil.copyfile(ROOT / "src/share/borrow/frame.rs", stage / "rustc_incremental/src/persist/frame.rs")
    if expansion:
        patches.append("expansion")
        shutil.copyfile(PATCHES / "expansion.rs", stage / "rustc_expand/src/expansion.rs")
    if expansion or sysroot_view:
        patches.append("expansion_metadata")
    if parser:
        patches.extend(["parser", "parse_scope"])
        module = stage / "rustc_parse/src/skyforge.rs"
        module.write_bytes((PATCHES / "parser.rs").read_bytes().replace(b"\r\n", b"\n"))
    if lazy:
        patches.append("lazy_cursor")
        shutil.copyfile(PATCHES / "lazy_cursor.rs", stage / "rustc_parse/src/parser/lazy_cursor.rs")
    if frontend:
        patches.extend(["bridge", "decoded", "capacity", "modules"])
        shutil.copyfile(PATCHES / "modules.rs", stage / "rustc_parse/src/modules.rs")
        shutil.copyfile(PATCHES / "capacity.rs", stage / "rustc_resolve/src/capacity.rs")
        shutil.copyfile(PATCHES / "bridge.rs", stage / "rustc_proc_macro/src/bridge/skyforge.rs")
        shutil.copyfile(PATCHES / "decoded.rs", stage / "rustc_metadata/src/decoded.rs")
    if sysroot_view:
        patches.append("sysroot_view")
        for name in ("file_view.rs", "sysroot_view.rs"):
            shutil.copyfile(PATCHES / name, stage / "rustc_metadata/src" / name)
    if lookups:
        patches.append("lookups")
        shutil.copyfile(PATCHES / "lookups.rs", stage / "rustc_metadata/src/lookups.rs")
    if candidates:
        patches.append("candidates")
    if owners:
        patches.append("owner")
        shutil.copyfile(PATCHES / "owner.rs", stage / "rustc_ast_lowering/src/owner.rs")
    if walks:
        patches.append("leaf")
        shutil.copyfile(PATCHES / "leaf.rs", stage / "rustc_ast_lowering/src/leaf.rs")
    def apply(name):
        apply_patch(stage, env, name)

    for name in patches:
        apply(name)
    for name in ("isolation.rs", "families.rs", "groups.rs", "layout.rs"):
        shutil.copyfile(PATCHES / name, stage / "rustc_monomorphize/src" / name)
    for name in ("stage.rs", "cleanup.rs", "journal.rs", "receipt.rs", "phases.rs", "kept.rs"):
        shutil.copyfile(PATCHES / name, stage / "rustc_interface/src" / name)
    shutil.copyfile(ROOT / "src/share/member.rs", stage / "rustc_interface/src/skyforge_member.rs")
    for name in ("batch.rs", "bitcode.rs", "audit.rs", "lowering.rs", "views.rs", "gate.rs"):
        shutil.copyfile(PATCHES / name, stage / "driver/src" / name)
    if recycle_inputs:
        shutil.copyfile(PATCHES / "recycle.rs", stage / "rustc_incremental/src/recycle.rs")
        for src in ("driver/src/batch.rs", "driver/src/bitcode.rs", "rustc_interface/src/stage.rs"):
            path = stage / src
            path.write_bytes(path.read_bytes().replace(b"\r\n", b"\n"))
        apply("recycle")


def check_target(stage, cargo, env):
    # An older prepared Cargo recognizes session commands but would put
    # development executables into the ordinary session's target tree.
    work = stage / "check-target"
    work.mkdir()
    (work / "Cargo.toml").write_text(
        '[package]\nname="probe"\nversion="0.0.0"\nedition="2021"\n[lib]\npath="lib.rs"\n[workspace]\n')
    (work / "lib.rs").touch()
    child = dict(env, CARGO_TARGET_DIR=str(work / "target"), SKYFORGE_SESSION_DRIVER="1",
                 SKYFORGE_MSVC_INCREMENTAL="tests", SKYFORGE_RUSTC_WORKERS="0", SKYFORGE_TEST_RUNTIME="0")
    subprocess.run([cargo, "test", "--skyforge-session", "--offline", "--no-run", "--lib", "-q"],
                   env=child, cwd=work, stdin=subprocess.DEVNULL, check=True)
    if not (work / "target/skyforge-dev").is_dir():
        raise RuntimeError("update Cargo with python tools/rustc.py --stable session-setup")


def compiler_flags(generate, profile, native, units):
    # These arguments build the experimental compiler. They must never
    # enter RUSTFLAGS, the session launcher or a project rustc invocation.
    flags = []
    if native:
        flags.append("-Ctarget-cpu=native")
    if units is not None:
        flags.append(f"-Ccodegen-units={units}")
    if generate:
        generate = generate.resolve()
        if "%" in str(generate):
            raise ValueError("do not use LLVM filename substitutions in the profile directory")
        generate.mkdir(parents=True, exist_ok=True)
        if any(generate.iterdir()):
            raise ValueError("use a new empty profile directory")
        flags.append(f"-Cprofile-generate={generate}")
    elif profile:
        profile = profile.resolve(strict=True)
        if not profile.is_file() or not profile.stat().st_size:
            raise ValueError("supply a merged llvm-profdata file")
        flags.append(f"-Cprofile-use={profile}")
    return flags


def stage_tools(stage, dest, tools):
    for path in tools:
        output = dest / path.relative_to(BIN)
        output.parent.mkdir(parents=True, exist_ok=True)
        if output.is_file() and not output.is_symlink() and output.samefile(path):
            continue
        # Replace names atomically. Never overwrite another component
        # through a hard link, or write through a running executable.
        staged = stage / "siblings" / path.relative_to(BIN)
        staged.parent.mkdir(parents=True, exist_ok=True)
        try:
            os.link(path, staged)
        except OSError:
            shutil.copy2(path, staged)
        staged.replace(output)


def toolchain_records(stage, dest, marker, rustc, env):
    # The last record enables the automatic host. Write it only after all
    # executables are in place and the matching upstream Cargo is present.
    tmp = stage / marker.name
    meta = rustc.stat()
    tmp.write_bytes(f"{meta.st_size} {meta.st_mtime_ns}\n{rustc}".encode())
    tmp.replace(marker)
    cargo = rustc.with_name("cargo" + SUFFIX)
    pin = dest / "skyforge-session-v3"
    fork = dest / ("skyforge-cargo" + SUFFIX)
    if (fork.is_file()
            and "commit-hash: 3acc79c0c841844675bc53a605922dbfc441e750"
            in benchmark.output(env, cargo, "-Vv").splitlines()):
        # A stale build of the same upstream revision may lack the client
        # test protocol. Never mark that build as a session executable.
        subprocess.run([fork, "test", "--skyforge-foreground", "--help"], env=env,
                       cwd=stage, stdout=subprocess.DEVNULL, check=True)
        stat = cargo.stat()
        tmp.write_bytes(f"{stat.st_size} {stat.st_mtime_ns}\n{cargo}".encode())
        tmp.replace(pin)
        return [pin]
    return []


def build(stage, *, partition=False, bitcode=False, candidates=False, owners=False, expansion=False, parser=False,
          frontend=False, lazy=False, host_generate=None, host_profile=None, host_native=False, host_units=None,
          query_view=False, sysroot_view=False, recycle_inputs=False, walks=False, lookups=False):
    if recycle_inputs and not bitcode:
        raise ValueError("--recycle-inputs needs --bitcode")
    env = benchmark.environment(STABLE)
    host_flags = compiler_flags(host_generate, host_profile, host_native, host_units)
    if host_generate:
        # Keep toolchain identity probes out of the training run.
        env["LLVM_PROFILE_FILE"] = str(stage / "probe-%m.profraw")
    rustc = Path(benchmark.output(env, "rustup", "which", "--toolchain", STABLE, "rustc"))
    version = benchmark.output(env, rustc, "-vV")
    fields = dict(line.split(": ", 1) for line in version.splitlines()[1:] if ": " in line)
    if (fields.get("host"), fields.get("commit-hash")) != (HOST, REV):
        raise RuntimeError(f"this experiment requires {HOST} at {REV}")
    compiler = rustc.parent.parent / "lib/rustlib/rustc-src/rust/compiler"
    runtime = BIN / ("sf_test_v2_" + REV[:16])
    library = BIN / "libcargo_skyforge.rlib"
    tools = [BIN / (name + SUFFIX) for name in ("skyforge", "skyforge-cargo", "cargo-skyforge")]
    portable = LINUX or partition
    if portable and not (BIN / ("skyforge-cargo" + SUFFIX)).is_file():
        tools.remove(BIN / ("skyforge-cargo" + SUFFIX))
    if portable and any((bitcode, candidates, owners, parser, frontend, lazy, query_view,
                         sysroot_view, recycle_inputs, walks, lookups, partition and expansion)):
        raise ValueError("unsupported compiler hooks for the portable driver")
    if not compiler.is_dir() or not all(p.exists() for p in [*tools, library]) or (
            not portable and not (runtime / "manifest").exists()):
        raise RuntimeError("install rustc-dev and run python tools/rustc.py --stable session-setup")
    if query_view:
        # The pinned Windows mmap implementation retains its deny-write
        # file handle until after unmapping. Do not assume this of upgrades.
        lock = tomllib.loads((compiler.parent / "Cargo.lock").read_text("utf-8"))
        expected = ("0.2.3", "723e3ebdcdc5c023db1df315364573789f8857c11b631a2fdfad7c00f5c046b4")
        maps = [(p["version"], p.get("checksum")) for p in lock["package"] if p["name"] == "memmap2"]
        if maps != [expected]:
            raise RuntimeError("unexpected memory mapping implementation")
    # The concrete backend constructor is an invariant of batch::start.
    backend = compiler / "rustc_codegen_llvm/src/back/llvm_backend.rs"
    if hashlib.sha256(backend.read_text("utf-8").encode()).hexdigest() != LLVM_BACKEND:
        raise RuntimeError("unknown LLVM backend implementation")
    metadata = compiler / "rustc_codegen_ssa/src/back/metadata.rs"
    if hashlib.sha256(metadata.read_text("utf-8").encode()).hexdigest() != METADATA_LOADER:
        raise RuntimeError("unknown rlib metadata extraction")
    for name, expected in GRAPH_INPUTS.items():
        if hashlib.sha256((compiler / name).read_text("utf-8").encode()).hexdigest() != expected:
            raise RuntimeError(f"unexpected dependency graph reader in {name}")
    for name, expected in LINK_INPUTS.items():
        source = compiler / "rustc_codegen_ssa/src" / name
        if hashlib.sha256(source.read_text("utf-8").encode()).hexdigest() != expected:
            raise RuntimeError(f"unknown linker object ordering in {name}")
    if bitcode:
        check_target(stage, BIN / "skyforge-cargo.exe", env)
    overlay = portable and not expansion
    crates = list(CRATES)
    if portable:
        crates = ["rustc_monomorphize"]
        if not overlay:
            crates.extend(["rustc_interface", "rustc_driver_impl"])
    parser = parser or lazy
    if frontend:
        parser = True
        for name, expected in FRONTEND_INPUTS.items():
            if hashlib.sha256((compiler.parent / name).read_text("utf-8").encode()).hexdigest() != expected:
                raise RuntimeError(f"unexpected proc macro or metadata source in {name}")
        crates.insert(crates.index("rustc_interface"), "rustc_proc_macro")
    if parser:
        # Parser and attribute types cross the syntax extension boundary.
        expansion = True
        for name, expected in PARSER_INPUTS.items():
            if hashlib.sha256((compiler / name).read_text("utf-8").encode()).hexdigest() != expected:
                raise RuntimeError(f"unexpected parser implementation in {name}")
        i = crates.index("rustc_interface")
        crates[i:i] = ["rustc_parse", "rustc_attr_parsing"]
    if walks:
        expr = compiler / "rustc_ast_lowering/src/expr.rs"
        expected = "6ed2267b8c5ad3c99e2cf5866a885078a25de476f96e75677558c350f1c4d3d0"
        if hashlib.sha256(expr.read_text("utf-8").encode()).hexdigest() != expected:
            raise RuntimeError("unexpected move-expression lowering implementation")
    if owners or walks:
        for name, expected in OWNER_INPUTS.items():
            if hashlib.sha256((compiler / name).read_text("utf-8").encode()).hexdigest() != expected:
                raise RuntimeError(f"unexpected HIR fingerprint implementation in {name}")
    if lookups:
        if not sysroot_view:
            raise ValueError("--lookups needs --sysroot-view")
        for name, expected in LOOKUP_INPUTS.items():
            if hashlib.sha256((compiler / name).read_text("utf-8").encode()).hexdigest() != expected:
                raise RuntimeError(f"unexpected external definition lookup implementation in {name}")
    if candidates or frontend or sysroot_view:
        for name, expected in RESOLUTION_INPUTS.items():
            source = compiler / "rustc_resolve/src" / name
            if hashlib.sha256(source.read_text("utf-8").encode()).hexdigest() != expected:
                raise RuntimeError(f"unexpected name resolution implementation in {name}")
    if expansion:
        for name, expected in EXPANSION_INPUTS.items():
            if hashlib.sha256((compiler / name).read_text("utf-8").encode()).hexdigest() != expected:
                raise RuntimeError(f"unexpected macro expansion implementation in {name}")
        # Consumers of SyntaxExtension must use the same expansion crate.
        # The metadata loader and buffer shared with LLVM stay in the sysroot.
        i = crates.index("rustc_interface")
        crates[i:i] = ["rustc_expand", "rustc_expand_queries", "rustc_builtin_macros", "rustc_metadata"]
    if sysroot_view:
        for name, expected in SYSROOT_INPUTS.items():
            if hashlib.sha256((compiler / name).read_text("utf-8").encode()).hexdigest() != expected:
                raise RuntimeError(f"unexpected metadata reader in {name}")
        if not expansion:
            crates.insert(crates.index("rustc_interface"), "rustc_metadata")
    if candidates or expansion or sysroot_view:
        crates.insert(crates.index("rustc_interface"), "rustc_resolve")
    for name in crates:
        shutil.copytree(compiler / name, stage / name)
    if frontend:
        # The compiler crate points straight at library/proc_macro.
        shutil.copytree(compiler.parent / "library/proc_macro/src", stage / "rustc_proc_macro/src")
    if portable:
        shutil.copytree(ROOT / "driver/src", stage / "driver/src")
        (stage / "src").mkdir()
        shutil.copyfile(ROOT / "src/protocol.rs", stage / "src/protocol.rs")
        patches = ["partition"]
        if expansion:
            patches.extend(["expansion", "expansion_metadata"])
            shutil.copyfile(PATCHES / "expansion.rs", stage / "rustc_expand/src/expansion.rs")
        for name in patches:
            apply_patch(stage, env, name)
        mono = stage / "rustc_monomorphize/src"
        if not LINUX:
            shutil.copyfile(PATCHES / "layout.rs", mono / "layout.rs")
        for name in ("groups.rs", "isolation.rs", "families.rs"):
            shutil.copyfile(PATCHES / name, mono / name)
    else:
        patch(stage, env, owners=owners, candidates=candidates, expansion=expansion, parser=parser,
              frontend=frontend, lazy=lazy, sysroot_view=sysroot_view, recycle_inputs=recycle_inputs,
              walks=walks, lookups=lookups)
    stage_variance(stage, compiler)
    cfg = dict(env, CFG_RELEASE=STABLE, CFG_VERSION=version.splitlines()[0].removeprefix("rustc "),
               CFG_VER_DATE=fields["commit-date"], CFG_VER_HASH=REV, CFG_RELEASE_CHANNEL="stable",
               RUSTC_INSTALL_BINDIR="bin", CFG_DEFAULT_CODEGEN_BACKEND="llvm",
               SKYFORGE_COMPILER_ID=REV + "-" + HOST, SKYFORGE_HOST=HOST)
    if LINUX:
        cfg["LIBRARY_PATH"] = os.pathsep.join(filter(None, [str(rustc.parent.parent / "lib"),
                                                            env.get("LIBRARY_PATH")]))
    if expansion or sysroot_view:
        cfg.update(CFG_VIRTUAL_RUST_SOURCE_BASE_DIR="/rustc/" + REV,
                   CFG_VIRTUAL_RUSTC_DEV_SOURCE_BASE_DIR="/rustc/" + REV)

    host = stage / "skyforge-bitcode-host.exe"
    view_host = stage / "skyforge-view-host.exe"

    def compile_crate(name, *args):
        print("Building", name, flush=True)
        # The compiler loads the toolchain DLLs. The session launcher must
        # also start from a normal shell with no toolchain bin on PATH.
        dynamic = [] if name == "skyforge" else ["-Cprefer-dynamic"]
        program = [rustc]
        settings = dict(cfg, RUSTC_BOOTSTRAP=name)
        if query_view and name == "sf_view_adapter":
            # Compile one type-checked constructor. The host checks both the
            # source bytes and the exact compiler types and constructor MIR.
            program = [view_host, "--sysroot", rustc.parent.parent, "--cfg", "skyforge_query_view"]
            settings["PATH"] = str(rustc.parent) + os.pathsep + settings["PATH"]
        if bitcode and name == "skyforge_rustc":
            # This host only compiles the experiment driver. It is never
            # installed or used for a project, a dependency or a test.
            program = [host, "--sysroot", rustc.parent.parent, "--cfg", "skyforge_bitcode"]
            settings["PATH"] = str(rustc.parent) + os.pathsep + settings["PATH"]
        flags = host_flags if name.startswith("sf_rustc_") or name == "skyforge_rustc" else ()
        subprocess.run([*program, "-Copt-level=3", *flags, *dynamic, "-Cdebuginfo=0",
                        "-Cstrip=debuginfo", "--crate-name", name, "-L", f"dependency={stage}",
                        *args], cwd=stage, check=True, env=settings)

    variants = {}
    if LINUX:
        libdir = rustc.parent.parent / "lib/rustlib" / HOST / "lib"
        variants["libc"], = [p for p in libdir.glob("liblibc-*.rmeta") if not p.with_suffix(".rlib").exists()]
    if query_view:
        adapter = stage / "view_adapter.rs"
        shutil.copyfile(PATCHES / adapter.name, adapter)
        compile_crate("skyforge_view_host", "--edition=2024", PATCHES / "view_host.rs", "-o", view_host)
        variants["sf_view_adapter"] = stage / "libsf_view_adapter.rlib"
        compile_crate("sf_view_adapter", "--edition=2024", "--crate-type=rlib", adapter,
                      "-o", variants["sf_view_adapter"])
    if expansion or sysroot_view:
        # The sysroot contains two builds of each crate. Select the
        # compiler-side ones reported by -Zls=root on the pinned rustc.
        libdir = rustc.parent.parent / "lib/rustlib" / HOST / "lib"
        twox = "1e9669bf0d542073" if LINUX else "019f0ded56ea7536"
        variants["twox_hash"] = (libdir / f"libtwox_hash-{twox}.rmeta").resolve(strict=True)
        if parser:
            name = "librustc_literal_escaper-15efa473a0fb6191.rmeta"
            variants["rustc_literal_escaper"] = (libdir / name).resolve(strict=True)
    for crate in crates:
        local = stage / crate
        manifest = tomllib.loads((local / "Cargo.toml").read_text("utf-8"))
        deps = [name.replace("-", "_") for name in manifest["dependencies"]]
        if crate == "rustc_driver_impl":
            deps.extend(["libc" if LINUX else "windows", "ctrlc"])
        if not LINUX and (crate in ("rustc_interface", "rustc_incremental") or (sysroot_view and crate == "rustc_metadata")):
            deps.append("windows")
        args = []
        if query_view and crate == "rustc_incremental":
            deps.append("sf_view_adapter")
            args += ["--cfg", "skyforge_query_view"]
        for dep in deps:
            args.extend(["--extern", f"{dep}={variants[dep]}" if dep in variants else dep])
        name = "sf_" + crate
        variants[crate] = stage / f"lib{name}.rlib"
        compile_crate(name, "-Zunstable-options", "-Zcrate-attr=feature(rustc_private)",
                      *(["--cfg", "skyforge_partition"] if overlay else []),
                      "--edition=2024", "--crate-type=rlib", "--cfg", 'feature="llvm"',
                      "--cfg", 'feature="max_level_info"', local / "src/lib.rs",
                      "-o", variants[crate], *args)

    exe = stage / ("skyforge-rustc" + SUFFIX)
    if bitcode:
        compile_crate("skyforge_bitcode_host", "--edition=2021", PATCHES / "bitcode_host.rs",
                      "-o", host)
    providers = (["--cfg", "skyforge_partition",
                  "--extern", f"sf_rustc_monomorphize={variants['rustc_monomorphize']}"]
                 if overlay else ["--extern", f"rustc_interface={variants['rustc_interface']}",
                                  "--extern", f"rustc_driver={variants['rustc_driver_impl']}"])
    compile_crate("skyforge_rustc", "--edition=2021", stage / "driver/src/main.rs",
                  "--cfg", "skyforge_shared",
                  "--extern", "rustc_arena", "--extern", "rustc_hir", "--extern", "tracing",
                  "--extern", f"cargo_skyforge={library}",
                  *providers,
                  *(["--extern", f"libc={variants['libc']}"] if LINUX else
                    ["-Clink-arg=/MANIFEST:EMBED", f"-Clink-arg=/MANIFESTINPUT:{ROOT / 'driver/windows.manifest.xml'}"]),
                  "-o", exe)
    for args in (["-vV"], ["--print", "sysroot"]):
        if benchmark.output(env, exe, *args) != benchmark.output(env, rustc, *args):
            raise RuntimeError(f"unexpected compiler identity for {args}")
    if portable:
        dest = ROOT / "target/partition/release" if partition else DEST
        dest.mkdir(parents=True, exist_ok=True)
        marker = dest / "skyforge-partition-v2"
        for version in (1, 2, 3):
            (dest / f"skyforge-session-v{version}").unlink(missing_ok=True)
        (dest / "skyforge-native-session-v1").unlink(missing_ok=True)
        (dest / "skyforge-partition-v1").unlink(missing_ok=True)
        marker.unlink(missing_ok=True)
        if not LINUX and runtime.is_dir():
            tools.extend(p for p in runtime.rglob("*") if p.is_file())
        stage_tools(stage, dest, tools)
        exe.replace(dest / exe.name)
        if overlay:
            tmp = stage / marker.name
            paths = [marker, dest / exe.name, *toolchain_records(stage, dest, marker, rustc, env)]
            paths.extend(dest / p.relative_to(BIN) for p in tools
                         if p.parent == runtime or p.name == "skyforge-cargo" + SUFFIX)
            manifest = {"version": tomllib.loads((ROOT / "Cargo.toml").read_text())["package"]["version"],
                        "host": HOST, "revision": REV,
                        "files": {p.relative_to(dest).as_posix(): hashlib.sha256(p.read_bytes()).hexdigest()
                                  for p in paths}}
            tmp.write_text(json.dumps(manifest, sort_keys=True), encoding="utf-8")
            tmp.replace(dest / "skyforge-component.json")
        print(dest / exe.name)
        return
    launcher = stage / "skyforge.exe"
    rotation = bitcode and query_view and sysroot_view and recycle_inputs
    compile_crate("skyforge", "--edition=2021", PATCHES / "session.rs",
                  *(["--cfg", "skyforge_bitcode"] if bitcode else []),
                  *(["--cfg", "skyforge_rotation"] if rotation else []),
                  "--extern", f"cargo_skyforge={library}", "-o", launcher)
    if benchmark.output(env, launcher, "--version") != benchmark.output(env, BIN / "skyforge.exe", "--version"):
        raise RuntimeError("unexpected experimental launcher version")
    DEST.mkdir(parents=True, exist_ok=True)
    marker = DEST / "skyforge-native-session-v1"
    for version in (1, 2, 3):
        (DEST / f"skyforge-session-v{version}").unlink(missing_ok=True)
    marker.unlink(missing_ok=True)
    tools.extend(p for p in runtime.rglob("*") if p.is_file())
    stage_tools(stage, DEST, (p for p in tools if p.name != launcher.name))
    exe.replace(DEST / exe.name)
    launcher.replace(DEST / launcher.name)
    (DEST / "skyforge-seed-v1").touch()
    if bitcode:
        toolchain_records(stage, DEST, marker, rustc, env)
    print(DEST / exe.name)


def parse_experiment(parser):
    """Build and test the same set of optional compiler hooks."""
    parser.add_argument("--development", action="store_true",
                        help="select --bitcode --query-view --sysroot-view --recycle-inputs")
    parser.add_argument("--lookups", action="store_true", help="probe per-compiler foreign definition lookups")
    options = parser.parse_args()
    if options.development:
        options.bitcode = options.query_view = options.sysroot_view = options.recycle_inputs = True
    del options.development
    if options.recycle_inputs and not options.bitcode:
        parser.error("--recycle-inputs requires --bitcode")
    if options.lookups and not options.sysroot_view:
        parser.error("--lookups requires --sysroot-view or --development")
    return options


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--partition", action="store_true", help="build the portable query override only")
    parser.add_argument("--bitcode", action="store_true",
                        help="enable the build-time hook for deferred ThinLTO bitcode links")
    parser.add_argument("--candidates", action="store_true",
                        help="compile the isolated late-resolution experiment")
    parser.add_argument("--owners", action="store_true", help="compile the HIR owner fingerprint experiment")
    parser.add_argument("--walks", action="store_true", help="compile the syntax traversal experiment")
    parser.add_argument("--expansion", action="store_true", help="compile the macro expansion experiment")
    parser.add_argument("--parser", action="store_true", help="also stage the parser (includes --expansion)")
    parser.add_argument("--lazy-cursor", action="store_true", dest="lazy",
                        help="also compile deferred parser snapshots (includes --parser)")
    parser.add_argument("--frontend", action="store_true",
                        help="include parser, proc macro, metadata and resolver allocation experiments")
    parser.add_argument("--query-view", action="store_true",
                        help="build the isolated, guarded Windows query-cache reader")
    parser.add_argument("--sysroot-view", action="store_true",
                        help="include the guarded Windows sysroot metadata reader")
    parser.add_argument("--recycle-inputs", action="store_true",
                        help="include the retired checkpoint experiment (requires --bitcode)")
    profile = parser.add_mutually_exclusive_group()
    profile.add_argument("--host-generate", type=Path, metavar="DIRECTORY",
                         help="instrument the experimental compiler for a separate training run")
    profile.add_argument("--host-profile", type=Path, metavar="PROFDATA",
                         help="use a merged LLVM profile when building the same compiler")
    parser.add_argument("--host-native", action="store_true",
                        help="build the experimental compiler for this CPU only")
    parser.add_argument("--host-units", type=int, choices=(1, 4, 16),
                        help="set the codegen unit count for building the experimental compiler")
    options = parse_experiment(parser)
    with tempfile.TemporaryDirectory(dir=ROOT / "target", prefix="compiler-") as temp:
        build(Path(temp), **vars(options))
