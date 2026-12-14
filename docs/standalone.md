# Standalone Skyforge preview

The Windows x64 installer is a single offline executable. It includes the host standard library, rustdoc, rustc's LLVM backend, the Skyforge driver, patched Cargo and the scheduler. You still need the MSVC linker and Windows SDK. Your project might need other native tools or downloads. The installer does not install project dependencies.

## Run the local build

In PowerShell, from the Skyforge repository, run the installer. It prints an absolute path. To select that exact version in the current terminal, use the following commands.

```powershell
$installer = Resolve-Path ./target/dist/skyforge-install-x86_64-pc-windows-msvc.exe
$lines = & $installer
if ($LASTEXITCODE) { throw "Skyforge installation failed" }
$root = $lines[0] -replace '^Installed ', ''
$env:PATH = "$root\bin;$env:PATH"
skyforge version -v
```

Only the two launchers live in this public bin directory. You can now change to any project.

| Command | Behavior |
| --- | --- |
| `skyforge test --release` | Run the selected Cargo with the Skyforge compiler scheduler |
| `cargo skyforge share test --release` | Schedule and share compatible histories. Requires an existing Cargo on PATH and Git or explicit copies |
| `skyforge cargo test --release` | Use the selected Cargo directly, without adding the scheduler |
| `skyforge enable` | Open a temporary pinned shell, using cmd.exe on Windows. Run ordinary Cargo commands there. Type `exit` to return |

The shell puts the bundled Cargo, rustc and rustdoc first on PATH for the entire session. This explicitly selects the pinned toolchain even if you change directory. Existing wrappers and compiler overrides can still affect Cargo. No shell profiles, registry values or project files are edited. The scheduler is available through `skyforge` or `cargo skyforge` inside the shell. To avoid interpreter discovery overhead, use the installed executables directly.

### Compatibility

The native launcher selects the host runtime next to itself. Outside the activated shell it requests system Cargo for a `rust-toolchain` or `rust-toolchain.toml` in the working directory or an ancestor, explicit compiler or rustdoc environment overrides, and explicit non-host targets in `--target` or `CARGO_BUILD_TARGET`. This requires system Cargo and the requested compiler. The launcher does not interpret all Cargo configuration, rustup overrides or custom toolchain selection. Set `SKYFORGE_SYSTEM=1` before invoking it for these projects. A failed build is never automatically rerun with a different compiler.

Ordinary source installations of cargo-skyforge remain on system Cargo. The standalone runtime uses nightly-2026-09-28. Neither the experimental function partitioner nor incremental MSVC links are enabled by default. See [driver details](driver.md). Use the project's regular toolchain for final validation.

## Build and test the installer

The packager uses Python 3.11+, Git and rustup. On Windows use the x86_64 MSVC host and install the C++ build tools. From the repository root run

```powershell
rustup toolchain install nightly-2026-09-28 --profile minimal --component rustc-dev
python tools/build_cargo.py --jobs 8
python tools/package.py
python tools/check_bundle.py target/dist/skyforge-install-x86_64-pc-windows-msvc.exe
```

The build checks out [Cargo 3d7cf6e93](https://github.com/rust-lang/cargo/tree/3d7cf6e937d6127d0f49881bf689c560b36d35c4) under `target/cargo-src`. It verifies the source against the [patch](../patches/cargo/0001-startup.patch) and builds using Cargo's own lockfile. The packager selects runtime files from rustup's rustc, rust-std and cargo component manifests. It skips PDBs and compiler development components, keeps Rust and Cargo notices, and substitutes the pinned driver and Cargo executable. For a stock Cargo control, add `--stock-cargo` to the packaging and smoke commands and use the resulting `-stock` installer.

The installer binds the compressed archive's SHA-256 digest into its bootstrap. It verifies a private copy before extracting regular files to a staging directory and publishes a complete version with a same-volume rename. Installations live under `%LOCALAPPDATA%\Skyforge\toolchains\<digest>` on Windows. Use `--root PATH` to choose another trusted parent. Existing complete versions are reused. There is no automatic pruning or online update. Only remove unused versions after their processes exit.

**Trust the installer and installation directory.** Digest verification detects damaged or mismatched payloads. It cannot identify a publisher or protect against replacement of the installer itself. These local builds are unsigned. Nothing is published or downloaded at installation. Release signing, redistribution review and packaged Linux and macOS validation are still outstanding. The manual Windows CI job builds and checks the installer without distributing it.

## Cargo measurements

Set `SKYFORGE_CARGO_TRACE=1` to print cumulative microsecond timestamps from Cargo's invocation clock. This is separate from compiler tracing. The optional `SKYFORGE_CARGO_CACHE` accepts an absolute, trusted local directory. It stores only the parsed Cargo.lock schema. Cargo still reads and locks the source, constructs the resolution with the current workspace, resolves versions and features, plans units and checks freshness.

The cache hashes every source byte and checks a payload checksum bound to that hash. A corrupt or mismatched entry falls back to parsing. A competing writer can displace an entry without changing its key validation. The versioned directory holds at most 64 published slots of up to 2 MiB each, plus transient staging files. Anyone able to write the cache could replace entries, so keep it outside untrusted repositories. The mode stays off by default. See the [measured costs](benchmarks.md) before using it.

Run these focused comparisons from the source repository after installation.

```powershell
$bundle = "$root\bin\skyforge.exe"
python tools/rustc.py oss ripgrep --bundle $bundle --cargo-phases --rounds 8
python tools/rustc.py oss itoa --bundle $bundle --agents 3 --rounds 6 --modes cargo bundle-direct bundle
```

The phase probe alternates cache hits and uncached parsing on one warm, unchanged target with no test execution. The parallel comparison includes edits, compilation, linking and all selected tests. Use `bundle-cache` to measure the scheduler with lockfile caching enabled.
