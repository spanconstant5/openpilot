# Build osm_seed.exe on Windows.
#
# Usage:
#   cd openpilot/selfdrive/navigation/route_learning
#   .\build_exe.ps1
#
# Produces:
#   dist\osm_seed.exe   — single-file, no runtime deps
#
# Requirements on the build machine (NOT needed at runtime):
#   * Python 3.10+ on PATH as `python`
#   * pyinstaller      — installed on demand below
#   * zstandard        — optional; bundled if present so the exe writes
#                         compressed bundles out of the box
#   * osmium           — pyosmium; powers the default Geofabrik-extract
#                         source (local multi-core PBF parsing)
#
# The exe runs the GUI when launched by double-click, and acts as the
# original CLI when invoked with `--headless`.

$ErrorActionPreference = "Stop"
$here = Split-Path -Parent $MyInvocation.MyCommand.Path

Write-Host "[build_exe] Using python: $(python --version)"
Write-Host "[build_exe] Installing build deps…"
python -m pip install --upgrade pip | Out-Null
python -m pip install pyinstaller zstandard osmium | Out-Null

Write-Host "[build_exe] Running PyInstaller…"
Push-Location $here
try {
  # --onefile:   single exe
  # --windowed:  no console pop-up when launched by double-click
  # --name:      output exe basename
  # --paths:     let the exe find sibling modules (schema.py, osm_seed.py)
  # --hidden-import: zstandard is imported lazily; pin it so PyInstaller
  #                   actually bundles it when present.
  # --collect-all osmium: pyosmium is a set of native extension modules
  #                   (osmium._osmium, osmium.io, …) PyInstaller can't
  #                   discover by static import analysis.
  python -m PyInstaller `
    --onefile `
    --windowed `
    --clean `
    --noconfirm `
    --name osm_seed `
    --paths "$here" `
    --hidden-import zstandard `
    --hidden-import osm_extract `
    --collect-all osmium `
    --collect-submodules tkinter `
    osm_seed_gui.py

  $out = Join-Path $here "dist\osm_seed.exe"
  if (Test-Path $out) {
    $size = (Get-Item $out).Length / 1MB
    Write-Host ("[build_exe] OK → {0} ({1:N1} MiB)" -f $out, $size)
  } else {
    Write-Error "[build_exe] expected $out was not produced"
  }
} finally {
  Pop-Location
}
