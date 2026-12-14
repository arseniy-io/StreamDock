$ErrorActionPreference = 'Stop'
$streamdockPython = Join-Path $PSScriptRoot '.venv\Scripts\python.exe'
if (-not (Test-Path -LiteralPath $streamdockPython -PathType Leaf)) {
    [Console]::Error.WriteLine('StreamDock: run install.bat first.')
    exit 1
}

$streamdockScript = Join-Path $PSScriptRoot 'scripts\streamdock_cli.py'
& $streamdockPython -X utf8 -u $streamdockScript @args
exit $LASTEXITCODE
