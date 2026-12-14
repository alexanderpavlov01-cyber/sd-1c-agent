$ErrorActionPreference = 'Stop'
Set-Location -LiteralPath $PSScriptRoot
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
& $runtime -X utf8 -B sd_worker.py 2>> .sd-worker.log
exit $LASTEXITCODE
