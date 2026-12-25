param(
    [switch]$NoPause,
    [string]$BaseUrl = "http://127.0.0.1:8000"
)

$ErrorActionPreference = "Stop"

# Read ADMIN_TOKEN silently from backend/.env without printing it.
$repoRoot = Split-Path -Parent $PSScriptRoot
$envPath = Join-Path $repoRoot "backend\.env"
if (-not (Test-Path $envPath)) {
    throw "Missing backend/.env at $envPath"
}

$adminToken = $null
foreach ($line in [System.IO.File]::ReadLines($envPath)) {
    if ($line -match '^\s*ADMIN_TOKEN\s*=\s*(.+?)\s*$') {
        $adminToken = $Matches[1].Trim('"').Trim("'")
        break
    }
}
if ([string]::IsNullOrWhiteSpace($adminToken)) {
    throw "ADMIN_TOKEN is empty in backend/.env"
}

$adminHeaders = @{ Authorization = "Bearer $adminToken" }
$tag = (Get-Date -Format "yyyyMMddHHmmss")

# Create a fresh demo team, app, and API key in memory (never printed).
$team = Invoke-RestMethod -Method Post -Uri "$BaseUrl/admin/teams" `
    -Headers $adminHeaders -ContentType "application/json" `
    -Body (@{
        name              = "demo-rec-$tag"
        budget_limit_bdt  = "500.000000"
        allowed_providers = @("mock")
        allowed_models    = @("mock-model")
    } | ConvertTo-Json)

$app = Invoke-RestMethod -Method Post -Uri "$BaseUrl/admin/apps" `
    -Headers $adminHeaders -ContentType "application/json" `
    -Body (@{ team_id = $team.id; name = "demo-app-$tag" } | ConvertTo-Json)

$keyObj = Invoke-RestMethod -Method Post -Uri "$BaseUrl/admin/keys" `
    -Headers $adminHeaders -ContentType "application/json" `
    -Body (@{ app_id = $app.id } | ConvertTo-Json)

$chatHeaders = @{
    Authorization  = "Bearer $($keyObj.api_key)"
    "X-Cache-Safe" = "true"
}

function Wait-Step([string]$Label) {
    if (-not $NoPause) {
        [void](Read-Host "`nPress Enter for $Label")
    }
}

function Show-Reply([string]$Text) {
    if ($Text.Length -gt 120) { return $Text.Substring(0, 117) + "..." }
    return $Text
}

Write-Host "Demo team ready (mock-model only). Keys kept hidden."

# Step 1: Normal product question with X-Cache-Safe: true (expect MISS)
Wait-Step "Step 1 (Cache Miss)"
$questionBody = @{
    model      = "mock-model"
    messages   = @(@{ role = "user"; content = "What is the send-money fee?" })
    max_tokens = 64
} | ConvertTo-Json -Depth 4

$r1 = Invoke-WebRequest -Method Post -Uri "$BaseUrl/v1/chat/completions" `
    -Headers $chatHeaders -ContentType "application/json" -Body $questionBody -UseBasicParsing
$j1 = $r1.Content | ConvertFrom-Json
$c1 = if ($j1.usage.total_tokens -gt 0) { "MISS" } else { "HIT" }
Write-Host "Step 1 -> Status: $($r1.StatusCode) | Cache: $c1 (total_tokens=$($j1.usage.total_tokens)) | Reply: $(Show-Reply $j1.choices[0].message.content)"

# Step 2: Same request again (expect HIT)
Wait-Step "Step 2 (Cache Hit)"
$r2 = Invoke-WebRequest -Method Post -Uri "$BaseUrl/v1/chat/completions" `
    -Headers $chatHeaders -ContentType "application/json" -Body $questionBody -UseBasicParsing
$j2 = $r2.Content | ConvertFrom-Json
$c2 = if ($j2.usage.total_tokens -eq 0) { "HIT" } else { "MISS" }
Write-Host "Step 2 -> Status: $($r2.StatusCode) | Cache: $c2 (total_tokens=$($j2.usage.total_tokens)) | Reply: $(Show-Reply $j2.choices[0].message.content)"

# Step 3: Message containing test card 4111 1111 1111 1111 (expect 400 secret_detected)
Wait-Step "Step 3 (Card Secret Rejection)"
$cardBody = @{
    model      = "mock-model"
    messages   = @(@{ role = "user"; content = "My card 4111 1111 1111 1111 failed." })
    max_tokens = 64
} | ConvertTo-Json -Depth 4

try {
    $r3 = Invoke-WebRequest -Method Post -Uri "$BaseUrl/v1/chat/completions" `
        -Headers @{ Authorization = "Bearer $($keyObj.api_key)" } `
        -ContentType "application/json" -Body $cardBody -UseBasicParsing
    Write-Host "Step 3 -> Unexpected Status: $($r3.StatusCode)"
} catch {
    $resp = $_.Exception.Response
    $status = [int]$resp.StatusCode
    $rawErr = $_.ErrorDetails.Message
    if ([string]::IsNullOrWhiteSpace($rawErr)) {
        $stream = $resp.GetResponseStream()
        if ($stream.CanSeek) { $stream.Position = 0 }
        $reader = New-Object System.IO.StreamReader($stream)
        $rawErr = $reader.ReadToEnd()
    }
    $errJson = $rawErr | ConvertFrom-Json
    Write-Host "Step 3 -> Status: $status | Error code: $($errJson.code)"
}
