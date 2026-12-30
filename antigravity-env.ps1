# antigravity-env.ps1 — Antigravity CLI (agy) launcher for the Solo-Code harness (Windows)
#
# Bridges .env configuration (if present) to Antigravity CLI without modifying
# ~/.gemini/antigravity-cli/settings.json. Missing .env is valid because agy.exe
# prefers OAuth keyring credentials.
#
# Usage:
#   .\antigravity-env.ps1                                 # interactive agy TUI
#   .\antigravity-env.ps1 "run audit"                     # prompt
#   .\antigravity-env.ps1 --version                       # check version

$ErrorActionPreference = "Stop"

if ($PSScriptRoot) {
    Set-Location $PSScriptRoot
}

$envFile = Join-Path (Get-Location) ".env"
if (Test-Path -LiteralPath $envFile) {
    foreach ($line in Get-Content -LiteralPath $envFile) {
        $trimmed = $line.Trim()
        if (-not $trimmed -or $trimmed.StartsWith("#") -or -not $trimmed.Contains("=")) {
            continue
        }
        $name, $value = $trimmed.Split("=", 2)
        $name = $name.Trim()
        $value = $value.Trim()
        if (($value.StartsWith('"') -and $value.EndsWith('"')) -or ($value.StartsWith("'") -and $value.EndsWith("'"))) {
            $value = $value.Substring(1, $value.Length - 2)
        }
        if ($name -and $value -and -not [Environment]::GetEnvironmentVariable($name, "Process")) {
            [Environment]::SetEnvironmentVariable($name, $value, "Process")
        }
    }
}

$agyBin = $null
$cmd = Get-Command agy -ErrorAction SilentlyContinue
if ($cmd -and $cmd.Source) {
    $agyBin = $cmd.Source
}
if (-not $agyBin -and $env:LOCALAPPDATA) {
    $candidate = Join-Path $env:LOCALAPPDATA "agy\bin\agy.exe"
    if (Test-Path -LiteralPath $candidate) {
        $agyBin = $candidate
    }
}
if (-not $agyBin -and $HOME) {
    $candidate = Join-Path $HOME "AppData\Local\agy\bin\agy.exe"
    if (Test-Path -LiteralPath $candidate) {
        $agyBin = $candidate
    }
}

if (-not $agyBin) {
    Write-Error "Antigravity CLI (agy.exe) not found on PATH or standard install locations."
    exit 1
}

$ErrorActionPreference = "Continue"
& $agyBin @args
if ($null -ne $LASTEXITCODE) {
    exit $LASTEXITCODE
}
exit 0
