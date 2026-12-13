# Called on a disposable, prebuilt OSS fixture by parallel.py.
param([string]$Tree, [string]$Project, [string]$Kind, [string]$Target, [int]$Rounds)
$ErrorActionPreference = 'Stop'
$env:CARGO_TARGET_DIR = Join-Path $Tree 'target/skyforge'
$testArgs = @('test', '--release', '--locked', '--offline', "--$Kind", $Target, '--', '--format=pretty')
Set-Location -LiteralPath $Tree
for ($trial = -1; $trial -lt $Rounds; $trial++) {
    $order = if ($trial % 2) { 'python', 'prepared' } else { 'prepared', 'python' }
    foreach ($arm in $order) {
        $timer = [Diagnostics.Stopwatch]::StartNew()
        $output = if ($arm -eq 'python') {
            python "$PSScriptRoot/rustc.py" cargo @testArgs 2>&1
        } else {
            & "$PSScriptRoot/skyforge.ps1" { cargo @testArgs } 2>&1
        }
        $timer.Stop()
        $result = @($output -match '^test result: ok')
        if ($LASTEXITCODE -ne 0 -or $result.Count -ne 1 -or !($output -match 'test skyforge_oracle ... ok') -or
            ($trial -ge 0 -and ($output -match "Compiling $Project "))) {
            throw ($output | Out-String)
        }
        [pscustomobject]@{
            project = $Project
            mode = $arm
            trial = $trial
            wall_ms = $timer.ElapsedMilliseconds
            result = $result[0]
        } | ConvertTo-Json -Compress
    }
}
