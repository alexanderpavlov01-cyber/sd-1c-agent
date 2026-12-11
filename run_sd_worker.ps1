$ErrorActionPreference = 'Stop'
Set-Location -LiteralPath $PSScriptRoot
$runtime = Join-Path $env:USERPROFILE '.cache/codex-runtimes/codex-primary-runtime/dependencies/python/python.exe'
if (-not (Get-Command codex.exe -ErrorAction SilentlyContinue)) {
    $cli = Get-ChildItem "$env:LOCALAPPDATA/OpenAI/Codex/bin" -Filter codex.exe -Recurse | Sort-Object LastWriteTime -Descending | Select-Object -First 1
    if (-not $cli) { throw 'Codex CLI missing' }
    $env:PATH = $cli.DirectoryName + ';' + $env:PATH
}
& $runtime -X utf8 -B sd_worker.py 2>> .sd-worker.log
exit $LASTEXITCODE
