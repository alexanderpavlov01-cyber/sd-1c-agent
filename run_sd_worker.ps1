param([int]$StartHour = -1, [int]$EndHour = -1)
$ErrorActionPreference = 'Stop'
Set-Location -LiteralPath $PSScriptRoot
$workerArgs = @()
if ($StartHour -ne -1 -or $EndHour -ne -1) {
    if ($StartHour -lt 0 -or $StartHour -ge $EndHour -or $EndHour -gt 23) { throw 'Invalid hours' }
    $hour = (Get-Date).Hour
    if ($hour -lt $StartHour -or $hour -ge $EndHour) { exit 0 }
    if (-not (Test-Path -LiteralPath .local/profile.json)) { throw 'Missing worker profile' }
    $workerArgs = @('--work-hours', $StartHour, $EndHour)
}
$runtime = Join-Path $env:USERPROFILE '.cache/codex-runtimes/codex-primary-runtime/dependencies/python/python.exe'
if (-not (Test-Path -LiteralPath $runtime)) { $runtime = (Get-Command python.exe -ErrorAction Stop).Source }
if (-not (Get-Command codex.exe -ErrorAction SilentlyContinue)) {
    $cli = Get-ChildItem "$env:LOCALAPPDATA/OpenAI/Codex/bin" -Filter codex.exe -Recurse | Sort-Object LastWriteTime -Descending | Select-Object -First 1
    if (-not $cli) { throw 'Codex CLI missing' }
    $env:PATH = $cli.DirectoryName + ';' + $env:PATH
}
if (-not (Test-Path .local/profile.json)) {
    & $runtime -X utf8 -B setup_agent.py
    exit $LASTEXITCODE
}
& $runtime -X utf8 -B sd_worker.py @workerArgs
exit $LASTEXITCODE
