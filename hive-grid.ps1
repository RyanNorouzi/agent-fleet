# Opens all 6 Hive agents in a 3x2 grid of Windows Terminal panes.
# Usage:   .\hive-grid.ps1                 (defaults to the current folder)
#          .\hive-grid.ps1 -Project "C:\path\to\repo"
#
# Requires: Windows Terminal (ships with Win11) + `opencode` on PATH.
# Make sure FCC (8082) and the Council (8099) are running first (they auto-start at login).
param(
  [string]$Project = (Get-Location).Path
)

if (-not (Get-Command wt.exe -ErrorAction SilentlyContinue)) {
  Write-Host "Windows Terminal (wt.exe) not found. Install it from the Microsoft Store." -ForegroundColor Red
  return
}

$d = '"' + $Project + '"'
function Pane($name) { "pwsh -NoExit -Command ""opencode --agent $name""" }

# Top row: queen | architect | backend   (split across)
# Bottom row: frontend | tester | reviewer (split each column down)
$parts = @(
  "new-tab -d $d --title queen $(Pane 'queen')",
  "split-pane -V --size 0.66 -d $d --title architect $(Pane 'architect')",
  "split-pane -V --size 0.5  -d $d --title backend $(Pane 'backend')",
  "split-pane -H --size 0.5  -d $d --title reviewer $(Pane 'reviewer')",
  "move-focus up",
  "move-focus left",
  "split-pane -H --size 0.5  -d $d --title tester $(Pane 'tester')",
  "move-focus up",
  "move-focus left",
  "split-pane -H --size 0.5  -d $d --title frontend $(Pane 'frontend')"
)

$wtArgs = ($parts -join " ; ")
Start-Process wt.exe -ArgumentList $wtArgs
Write-Host "Launched the Hive grid: queen | architect | backend  /  frontend | tester | reviewer"
