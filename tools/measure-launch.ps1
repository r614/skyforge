# Called on a disposable, prebuilt OSS fixture by parallel.py.
param([string]$Tree, [string]$Project, [string]$Kind, [string]$Target, [int]$Rounds)
$ErrorActionPreference = 'Stop'
$env:CARGO_TARGET_DIR = Join-Path $Tree 'target/skyforge'
$testArgs = @('test', '--release', '--locked', '--offline', "--$Kind", $Target, '--', '--format=pretty')
$env:CARGO_BUILD_BUILD_DIR = $env:CARGO_TARGET_DIR
Set-Location -LiteralPath $Tree
# Group by compiler-wrapper fingerprint. Alternating between a wrapped
# and unwrapped Cargo invocation charges the first arm for compiler probes.
foreach ($pair in @(@('python', 'prepared'), @('scheduled', 'direct'))) {
    for ($trial = -1; $trial -lt $Rounds; $trial++) {
        $order = if ($trial % 2) { $pair } else { $pair[1], $pair[0] }
        foreach ($arm in $order) {
            $cache = Join-Path $env:CARGO_TARGET_DIR '.rustc_info.json'
            if ($trial -ge 0) { $before = (Get-FileHash -LiteralPath $cache).Hash }
            $timer = [Diagnostics.Stopwatch]::StartNew()
            $output = if ($arm -eq 'python') {
                python "$PSScriptRoot/rustc.py" cargo @testArgs 2>&1
            } elseif ($arm -eq 'direct') {
                & "$PSScriptRoot/skyforge.ps1" -ScheduledArgs $testArgs 2>&1
            } elseif ($arm -eq 'scheduled') {
                & "$PSScriptRoot/skyforge.ps1" { cargo skyforge @testArgs } 2>&1
            } else {
                & "$PSScriptRoot/skyforge.ps1" { cargo @testArgs } 2>&1
            }
            $timer.Stop()
            if ($trial -ge 0 -and $before -ne (Get-FileHash -LiteralPath $cache).Hash) {
                throw "Compiler probe cache changed in $arm"
            }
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
}
