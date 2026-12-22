# Compiles all Qt Designer .ui files in master_py/ui/forms/ into master_py/ui/generated/
$ErrorActionPreference = "Stop"

$RepoRoot = Resolve-Path (Join-Path $PSScriptRoot "..")
$FormsDir = Join-Path $RepoRoot "master_py\ui\forms"
$OutDir = Join-Path $RepoRoot "master_py\ui\generated"

if (-not (Test-Path $OutDir)) {
    New-Item -ItemType Directory -Path $OutDir | Out-Null
}

$VenvUic = Join-Path $RepoRoot ".venv\Scripts\pyside6-uic.exe"
if (Test-Path $VenvUic) {
    $Uic = $VenvUic
} else {
    $Cmd = Get-Command "pyside6-uic" -ErrorAction SilentlyContinue
    if (-not $Cmd) {
        Write-Error "pyside6-uic not found in .venv\Scripts or PATH."
        exit 1
    }
    $Uic = $Cmd.Source
}

$UiFiles = Get-ChildItem -Path $FormsDir -Filter "*.ui" | Sort-Object Name
if ($UiFiles.Count -eq 0) {
    Write-Warning "No .ui files found in $FormsDir"
    exit 0
}

foreach ($File in $UiFiles) {
    $Base = [System.IO.Path]::GetFileNameWithoutExtension($File.Name)
    $OutFile = Join-Path $OutDir ("ui_" + $Base + ".py")
    Write-Host "Compiling $($File.Name) -> ui_$Base.py"
    & $Uic $File.FullName -o $OutFile
    if ($LASTEXITCODE -ne 0) {
        Write-Error "pyside6-uic failed for $($File.FullName)"
        exit $LASTEXITCODE
    }
}

Write-Host "Compiled $($UiFiles.Count) UI form(s) successfully."
