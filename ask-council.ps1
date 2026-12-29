# One-shot CLI for the council. Usage:  .\ask-council.ps1 "your hard question"
param([Parameter(Mandatory, ValueFromRemainingArguments = $true)] $Question)
$q = ($Question -join ' ')
$body = @{ model = "council"; messages = @(@{ role = "user"; content = $q }); stream = $false } | ConvertTo-Json -Depth 5
try {
  $r = Invoke-RestMethod -Uri "http://127.0.0.1:8099/v1/chat/completions" -Method Post -Body $body -ContentType "application/json" -TimeoutSec 300
  Write-Host ""
  Write-Host $r.choices[0].message.content
} catch {
  Write-Host "Council error: $($_.Exception.Message)" -ForegroundColor Red
  Write-Host "Is council-server running (port 8099) and FCC running (port 8082)?" -ForegroundColor Yellow
}
