<#
.SYNOPSIS
    Daily lifecycle manager for the Windows Docker Desktop X20 production stack.
.EXAMPLE
    .\deploy\windows\stack.ps1 status
    .\deploy\windows\stack.ps1 logs app
    .\deploy\windows\stack.ps1 restart
    .\deploy\windows\stack.ps1 publish-roles -SourceCsv C:\Users\me\.x20-prod-local\roles_source.csv
#>
param(
    [Parameter(Position = 0)]
    [ValidateSet("up", "down", "restart", "status", "ps", "logs", "build", "publish-roles")]
    [string]$Command = "status",
    [string]$Service = "",
    [string]$LocalDir = (Join-Path $HOME ".x20-prod-local"),
    [string]$SourceCsv = (Join-Path $HOME ".x20-prod-local\roles_source.csv")
)

$ErrorActionPreference = "Stop"
$RepoDir = (Resolve-Path (Join-Path $PSScriptRoot "..\..")).Path
$EnvFile = Join-Path $LocalDir ".env.prod"
$PersistCompose = Join-Path $LocalDir "docker-compose.local-persist.yml"
$RolesDir = Join-Path $LocalDir "roles"
$RolesFile = Join-Path $RolesDir "roles.json"

if (-not (Test-Path $EnvFile)) {
    throw "Missing $EnvFile. Run deploy\windows\bootstrap.ps1 first."
}

$UsePaddle = $false
foreach ($line in Get-Content -Path $EnvFile -Encoding UTF8) {
    if ($line -eq "USE_PADDLE_OCR=true") { $UsePaddle = $true }
}

$ComposeArgs = @(
    "compose", "-p", "x20-prod",
    "-f", (Join-Path $RepoDir "docker-compose.yml"),
    "-f", (Join-Path $RepoDir "deploy\proxy\docker-compose.proxy.yml")
)
if (Test-Path $PersistCompose) {
    $ComposeArgs += @("-f", $PersistCompose)
}
if ($UsePaddle) {
    $ComposeArgs += @("-f", (Join-Path $RepoDir "deploy\proxy\docker-compose.paddle.yml"))
}
if (Test-Path $RolesFile) {
    $ComposeArgs += @("-f", (Join-Path $RepoDir "deploy\proxy\docker-compose.roles.yml"))
}
$ComposeArgs += @("--env-file", $EnvFile, "--profile", "nginx")

switch ($Command) {
    "up"      { & docker @ComposeArgs up -d --wait }
    "down"    { & docker @ComposeArgs down }
    "restart" { & docker @ComposeArgs restart }
    "status"  { & docker @ComposeArgs ps }
    "ps"      { & docker @ComposeArgs ps }
    "build"   { & docker @ComposeArgs build }
    "logs" {
        if ($Service) { & docker @ComposeArgs logs -f $Service }
        else          { & docker @ComposeArgs logs --tail 100 }
    }
    "publish-roles" {
        if (-not (Test-Path $SourceCsv)) {
            throw "Roles CSV not found: $SourceCsv"
        }
        Push-Location $RepoDir
        try {
            & uv run --frozen python -m scripts.wps_role_snapshot publish $SourceCsv $RolesFile
            & uv run --frozen python -m scripts.wps_role_snapshot inspect $RolesFile
        } finally {
            Pop-Location
        }
        Write-Host "Role snapshot published to $RolesFile"
    }
}
