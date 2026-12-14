# Run in the caller's shell without keeping a launcher process resident.
param(
    [Parameter(ParameterSetName='Block')][switch]$StableNative,
    [Parameter(Mandatory, Position=0, ParameterSetName='Block')][scriptblock]$Command,
    [Parameter(Mandatory, ParameterSetName='Scheduled')][string[]]$ScheduledArgs
)
$ErrorActionPreference = 'Stop'
$directory = if ($StableNative) { 'stable' } else { 'pinned' }
$install = Join-Path $PSScriptRoot "../target/$directory"
$marker = Join-Path $install 'sysroot'
if (!(Test-Path -LiteralPath $marker)) { throw "Missing $marker. Run the matching rustc.py setup command." }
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
if ($StableNative) {
    $settings.RUSTUP_TOOLCHAIN = '1.100.1'
    $settings.SKYFORGE_NATIVE_SCHEDULE = '1'
    $settings.RUSTC_BOOTSTRAP = $null
} elseif ($null -eq $env:SKYFORGE_SEMANTIC_DIR) {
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
    if ($PSCmdlet.ParameterSetName -eq 'Scheduled') {
        # Cargo normally discovers cargo-skyforge and passes it "skyforge"
        # as argv[1]. We already know the exact wrapper and pinned Cargo.
        & "$bin/cargo-skyforge.exe" skyforge @ScheduledArgs
    } else {
        & $Command
    }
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
