# claude-grid.ps1 - launch a FLEET of Claude Code agents, tiled side by side.
#
# Two modes:
#   (default) each agent in its OWN git worktree (so they never overwrite each other),
#             all on your REAL Claude login.
#   -Free     each agent routed through FCC on a DIFFERENT free model (cross-model
#             auditing of the SAME checkout). Real Claude login untouched.
#
# Usage:
#   .\claude-grid.ps1                       # 3 real-Claude agents, each own worktree
#   .\claude-grid.ps1 -Count 4
#   .\claude-grid.ps1 -Free -Count 3        # 3 agents, 3 different free models, same repo
#   .\claude-grid.ps1 -Repo "C:\path\repo" -Count 2
#   .\claude-grid.ps1 -NoWorktree           # agents share the one checkout
#
# Clean up worktrees later:  git -C <repo> worktree remove <repo>-agentN
# Requires: claude CLI + git + Windows Terminal.

param(
  [string]$Repo = (Get-Location).Path,
  [int]$Count = 3,
  [switch]$NoWorktree,
  [switch]$Free
)

# diverse free models for -Free mode (cycled across panes) - mix families for real cross-audit
$FreeModels = @(
  "claude-opus-5-5",
  "anthropic/groq/openai/gpt-oss-120b",
  "claude-sonnet-5-5",
  "anthropic/groq/qwen/qwen3.8-27b",
  "claude-haiku-5-5",
  "anthropic/anthropic/claude-opus-4-8"
)

if ($Count -lt 1 -or $Count -gt 6) { Write-Host "Count must be 1-6." -ForegroundColor Red; return }
if (-not (Test-Path (Join-Path $Repo ".git"))) { Write-Host "$Repo is not a git repository." -ForegroundColor Red; return }
foreach ($exe in @("wt.exe","claude","git")) {
  if (-not (Get-Command $exe -ErrorAction SilentlyContinue)) { Write-Host "$exe not found on PATH." -ForegroundColor Red; return }
}
if ($Free) { $NoWorktree = $true }   # cross-model audit works on one shared checkout

# --- working directory per agent ---
$dirs = @()
if ($NoWorktree) {
  1..$Count | ForEach-Object { $dirs += $Repo }
} else {
  $existing = (git -C $Repo worktree list --porcelain) -match '^worktree ' -replace '^worktree ', ''
  for ($i = 1; $i -le $Count; $i++) {
    $path = "$Repo-agent$i"; $branch = "agent/$i"; $norm = $path -replace '\\','/'
    if ($existing -contains $norm -or (Test-Path $path)) { Write-Host "Reusing worktree: $path" }
    else {
      Write-Host "Creating worktree: $path (branch $branch)"
      git -C $Repo worktree add -b $branch $path 2>$null
      if ($LASTEXITCODE -ne 0) { git -C $Repo worktree add $path $branch 2>$null }
      if (-not (Test-Path $path)) { Write-Host "  failed; using main checkout" -ForegroundColor Yellow; $path = $Repo }
    }
    $dirs += $path
  }
}

function Pane($dir, $idx) {
  $cd = "Set-Location '$dir'; "
  if ($Free) {
    $m = $FreeModels[$idx % $FreeModels.Count]
    $envset = "`$env:ANTHROPIC_BASE_URL='http://127.0.0.1:8082'; `$env:ANTHROPIC_AUTH_TOKEN='fcc-local'; `$env:ANTHROPIC_MODEL='$m'; `$env:ANTHROPIC_SMALL_FAST_MODEL='claude-haiku-5-5'; "
    return "pwsh -NoExit -Command ""$envset${cd}Write-Host 'model: $m' -ForegroundColor Cyan; claude"""
  }
  return "pwsh -NoExit -Command ""${cd}claude"""
}
function Title($idx) { if ($Free) { "m$($idx+1)" } else { "agent$($idx+1)" } }

# --- build the Windows Terminal grid (two balanced rows) ---
$top = [math]::Ceiling($Count / 2)
$parts = @()
$parts += "new-tab -d ""$($dirs[0])"" --title $(Title 0) $(Pane $dirs[0] 0)"
for ($i = 1; $i -lt $top; $i++) {
  $frac = [math]::Round(1 - 1.0/($top - $i + 1), 3)
  $parts += "split-pane -V --size $frac -d ""$($dirs[$i])"" --title $(Title $i) $(Pane $dirs[$i] $i)"
}
$bottomCount = $Count - $top
if ($bottomCount -gt 0) {
  for ($j = 0; $j -lt ($top - 1); $j++) { $parts += "move-focus left" }
  for ($k = 0; $k -lt $bottomCount; $k++) {
    $idx = $top + $k
    $parts += "split-pane -H --size 0.5 -d ""$($dirs[$idx])"" --title $(Title $idx) $(Pane $dirs[$idx] $idx)"
    $parts += "move-focus up"; $parts += "move-focus right"
  }
}

Start-Process wt.exe -ArgumentList ($parts -join " ; ")
Write-Host ""
if ($Free) { Write-Host "Launched $Count free-model agents (cross-audit, shared checkout)." -ForegroundColor Green }
else {
  Write-Host "Launched $Count Claude Code agents (real login)." -ForegroundColor Green
  if (-not $NoWorktree) { Write-Host "Each in its own worktree. Cleanup: git -C $Repo worktree remove <path>" -ForegroundColor DarkGray }
}
