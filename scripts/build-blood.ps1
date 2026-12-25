<#
.SYNOPSIS
Builds blood\main.blood into a scratch executable and runs the smoke suite.

.DESCRIPTION
Builds the Blood engine with:
  blood build editblood.main -o <OutFile> --release --opt 3 --lto thin

The source is staged into a scratch directory beside -OutFile (main.blood and
package.blood copied from the repo) so the compiler's .blood cache and the
output never land in the tracked blood\ directory. The script refuses to write
over blood\editblood.exe, which is the tracked default binary.

After the build it runs scripts\smoke-parity.py against the freshly built
binary (SPEC smoke checklist plus the engine-agnostic fixture checks).

.PARAMETER OutFile
Where to write the built executable. Default:
  S:\artifacts\forgers-blood-20261226\orin\build\editblood.exe

.PARAMETER BloodExe
Path to blood.exe. Default: C:\Users\nathan\AppData\Local\Programs\Blood\bin\blood.exe

.PARAMETER SkipSmoke
Build only; do not run the smoke suite.

.PARAMETER SmokeOnly
Skip the build and smoke the existing -OutFile binary.

.EXAMPLE
powershell -NoProfile -ExecutionPolicy Bypass -File scripts\build-blood.ps1
#>
[CmdletBinding()]
param(
    [string]$OutFile = "S:\artifacts\forgers-blood-20261226\orin\build\editblood.exe",
    [string]$BloodExe = "C:\Users\nathan\AppData\Local\Programs\Blood\bin\blood.exe",
    [switch]$SkipSmoke,
    [switch]$SmokeOnly
)

$ErrorActionPreference = "Stop"
$Repo = (Resolve-Path (Join-Path $PSScriptRoot "..")).Path
$DefaultBinary = [System.IO.Path]::GetFullPath((Join-Path $Repo "blood\editblood.exe"))
$OutFull = [System.IO.Path]::GetFullPath($OutFile)

if ($OutFull -ieq $DefaultBinary) {
    throw "Refusing to overwrite the tracked default binary '$DefaultBinary'. Pass a scratch -OutFile under S:\artifacts."
}

$OutDir = Split-Path -Parent $OutFull
New-Item -ItemType Directory -Force -Path $OutDir | Out-Null

if (-not $SmokeOnly) {
    if (-not (Test-Path -LiteralPath $BloodExe)) {
        throw "Blood compiler not found at '$BloodExe'. Pass -BloodExe <path>."
    }
    $SrcDir = Join-Path $OutDir "src"
    if (Test-Path -LiteralPath $SrcDir) { Remove-Item -LiteralPath $SrcDir -Recurse -Force }
    New-Item -ItemType Directory -Force -Path $SrcDir | Out-Null
    foreach ($f in @("main.blood", "package.blood")) {
        $src = Join-Path $Repo "blood\$f"
        if (-not (Test-Path -LiteralPath $src)) { throw "Missing source file '$src'." }
        Copy-Item -LiteralPath $src -Destination (Join-Path $SrcDir $f) -Force
    }
    $srcHash = (Get-FileHash -Algorithm SHA256 -LiteralPath (Join-Path $SrcDir "main.blood")).Hash
    Write-Output ("build: staging " + (Join-Path $Repo "blood\main.blood") + " (sha256 " + $srcHash + ")")
    Write-Output ("build: & '" + $BloodExe + "' build editblood.main -o '" + $OutFull + "' --release --opt 3 --lto thin")
    $sw = [System.Diagnostics.Stopwatch]::StartNew()
    Push-Location -LiteralPath $SrcDir
    try {
        & $BloodExe build editblood.main -o $OutFull --release --opt 3 --lto thin
        $buildRc = $LASTEXITCODE
    } finally {
        Pop-Location
    }
    $sw.Stop()
    if ($buildRc -ne 0) { throw "blood build failed with exit code $buildRc" }
    if (-not (Test-Path -LiteralPath $OutFull)) { throw "blood build exited 0 but '$OutFull' was not created." }
    $exe = Get-Item -LiteralPath $OutFull
    $exeHash = (Get-FileHash -Algorithm SHA256 -LiteralPath $OutFull).Hash
    Write-Output ("build: ok in " + $sw.ElapsedMilliseconds + " ms -> " + $OutFull + " (" + $exe.Length + " bytes, sha256 " + $exeHash + ")")
} else {
    if (-not (Test-Path -LiteralPath $OutFull)) { throw "-SmokeOnly: binary not found at '$OutFull'." }
    Write-Output ("build: skipped (-SmokeOnly); smoking " + $OutFull)
}

if ($SkipSmoke) {
    Write-Output "smoke: skipped (-SkipSmoke)"
    exit 0
}

$py = Get-Command python -ErrorAction SilentlyContinue
if (-not $py) { throw "python not found on PATH; needed for the smoke suite." }
$smoke = Join-Path $PSScriptRoot "smoke-parity.py"
$WorkDir = Join-Path $OutDir "smoke-work"
$SmokeJson = Join-Path $OutDir "build-smoke.json"
Write-Output ("smoke: python '" + $smoke + "' --engines blood --blood-binary '" + $OutFull + "' --work '" + $WorkDir + "' --json '" + $SmokeJson + "'")
& $py.Source $smoke --engines blood --blood-binary $OutFull --work $WorkDir --json $SmokeJson
if ($LASTEXITCODE -ne 0) {
    throw "smoke failed for '$OutFull' (exit $LASTEXITCODE); details in $SmokeJson"
}
Write-Output ("smoke: ok (" + $SmokeJson + ")")
exit 0
