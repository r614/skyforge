# Run in the caller's shell without keeping a launcher process resident.
param([Parameter(Mandatory)][scriptblock]$Command)
$ErrorActionPreference = 'Stop'
$install = Join-Path $PSScriptRoot '../target/pinned'
$marker = Join-Path $install 'sysroot'
if (!(Test-Path -LiteralPath $marker)) { throw 'Run python tools/rustc.py setup first' }
$root = [IO.File]::ReadAllText($marker)
$bin = [IO.Path]::GetFullPath((Join-Path $install 'release'))
foreach ($program in @("$root\bin\cargo.exe", "$bin\skyforge-rustc.exe", "$bin\cargo-skyforge.exe")) {
    if (!(Test-Path -LiteralPath $program -PathType Leaf)) { throw "Missing $program. Rerun setup." }
}
$settings = @{
    PATH = "$root\bin;$root\lib;$bin;$env:PATH"
    CARGO = Join-Path $root 'bin/cargo.exe'
    RUSTC = Join-Path $bin 'skyforge-rustc.exe'
    RUSTUP_TOOLCHAIN = 'nightly-2026-09-28'
    SKYFORGE_PHASE_LINK = '1'
}
if ($null -eq $env:SKYFORGE_SEMANTIC_DIR) {
    $common = $null
    if (Test-Path -LiteralPath '.git' -PathType Container) {
        $common = Join-Path $PWD '.git'
    } elseif (Get-Command git -CommandType Application -ErrorAction SilentlyContinue) {
        $common = git rev-parse --path-format=absolute --git-common-dir 2>$null
    }
    if (!$common) { $common = Join-Path $PWD 'target' }
    $settings.SKYFORGE_SEMANTIC_DIR = Join-Path $common 'skyforge/semantic'
}
$saved = @{}
try {
    foreach ($key in $settings.Keys) {
        $saved[$key] = [Environment]::GetEnvironmentVariable($key)
        [Environment]::SetEnvironmentVariable($key, $settings[$key])
    }
    & $Command
    $status = $LASTEXITCODE
} finally {
    foreach ($key in $saved.Keys) {
        if ($null -eq $saved[$key]) {
            Remove-Item -LiteralPath "Env:$key" -ErrorAction SilentlyContinue
        } else {
            [Environment]::SetEnvironmentVariable($key, $saved[$key])
        }
    }
}
exit $status
