<#
.SYNOPSIS
    One-shot Windows bootstrap script for the 5-service Docker Desktop production stack.
.DESCRIPTION
    Generates a self-signed SAN TLS certificate, renders nginx.conf preserving
    zero-query OAuth logging ($uri only), creates strong random DB/Redis/MinIO
    credentials, prompts for WPS_APP_SECRET with masked input (never echoed),
    provisions the MinIO bucket + least-privilege user, runs Alembic migrations,
    and brings up the full HTTPS stack.

    All secrets and runtime files are written to $LocalDir (default:
    $HOME\.x20-prod-local) outside the Git repository.
#>
param(
    [string]$LocalDir = (Join-Path $HOME ".x20-prod-local"),
    [string]$WpsAppId = "WPS_DEMO_APP_ID",
    [string]$WpsRedirectUri = "https://127.0.0.1:8443/auth/wps/callback",
    [string]$MinioImage = "cgr.dev/chainguard/minio:latest",
    [string]$MinioClientImage = "cgr.dev/chainguard/minio-client:latest",
    [int]$HttpPort = 8080,
    [int]$HttpsPort = 8443,
    [switch]$UsePaddleOcr,
    [switch]$SkipWpsSecretPrompt
)

$ErrorActionPreference = "Stop"
$RepoDir = (Resolve-Path (Join-Path $PSScriptRoot "..\..")).Path
$CertsDir = Join-Path $LocalDir "certs"
$RolesDir = Join-Path $LocalDir "roles"
$EnvFile = Join-Path $LocalDir ".env.prod"
$NginxConf = Join-Path $LocalDir "nginx.conf"
$PersistCompose = Join-Path $LocalDir "docker-compose.local-persist.yml"

function New-RandomSecret {
    $bytes = New-Object byte[] 24
    $rng = [System.Security.Cryptography.RandomNumberGenerator]::Create()
    try { $rng.GetBytes($bytes) } finally { $rng.Dispose() }
    return ([Convert]::ToBase64String($bytes) -replace '\+', '-' -replace '/', '_' -replace '=', '')
}

if (-not (Get-Command docker -ErrorAction SilentlyContinue)) {
    throw "Docker Desktop is required. Install Docker Desktop with WSL2 backend first."
}

New-Item -ItemType Directory -Force -Path $LocalDir, $CertsDir, $RolesDir | Out-Null

# 1. Detect primary LAN IPv4 address for optional LAN trial access.
$LanIp = $null
try {
    $ipObj = Get-NetIPAddress -AddressFamily IPv4 -ErrorAction SilentlyContinue |
        Where-Object { $_.IPAddress -notlike "127.*" -and $_.IPAddress -notlike "169.254.*" -and $_.InterfaceAlias -notlike "*WSL*" -and $_.InterfaceAlias -notlike "*vEthernet*" } |
        Select-Object -First 1
    if ($ipObj) { $LanIp = $ipObj.IPAddress }
} catch { }

$ServerNames = "127.0.0.1 localhost"
$SanList = "DNS:localhost,IP:127.0.0.1"
if ($LanIp) {
    $ServerNames = "$ServerNames $LanIp"
    $SanList = "$SanList,IP:$LanIp"
}

# 2. Generate 365-day self-signed SAN TLS certificate (via OpenSSL if present, else PowerShell/alpine).
$FullchainPath = Join-Path $CertsDir "fullchain.pem"
$PrivkeyPath = Join-Path $CertsDir "privkey.pem"
if (-not (Test-Path $FullchainPath) -or -not (Test-Path $PrivkeyPath)) {
    Write-Host "Generating self-signed SAN TLS certificate ($SanList)..."
    if (Get-Command openssl -ErrorAction SilentlyContinue) {
        & openssl req -x509 -newkey rsa:2048 -nodes -sha256 -days 365 `
            -keyout $PrivkeyPath `
            -out $FullchainPath `
            -subj "/CN=127.0.0.1/O=Inspection Entry Local Prod" `
            -addext "subjectAltName=$SanList" `
            -addext "basicConstraints=critical,CA:FALSE" `
            -addext "keyUsage=critical,digitalSignature,keyEncipherment" `
            -addext "extendedKeyUsage=serverAuth" 2>$null
    } else {
        # Fallback: generate cert using ephemeral alpine/openssl container so Windows hosts without openssl work seamlessly.
        $dockerCertMount = ($CertsDir -replace '\\', '/')
        & docker run --rm -v "${dockerCertMount}:/certs" alpine/openssl req -x509 -newkey rsa:2048 -nodes -sha256 -days 365 `
            -keyout /certs/privkey.pem `
            -out /certs/fullchain.pem `
            -subj "/CN=127.0.0.1/O=Inspection Entry Local Prod" `
            -addext "subjectAltName=$SanList" `
            -addext "basicConstraints=critical,CA:FALSE" `
            -addext "keyUsage=critical,digitalSignature,keyEncipherment" `
            -addext "extendedKeyUsage=serverAuth"
    }
}

# 3. Render nginx.conf preserving x20_no_query ($uri only — NEVER $request/$request_uri/$args).
$TemplatePath = Join-Path $RepoDir "deploy\proxy\nginx.conf.template"
$NginxContent = Get-Content -Path $TemplatePath -Raw -Encoding UTF8
if ($NginxContent -notmatch 'log_format x20_no_query') {
    throw "Template is missing required x20_no_query log_format."
}
$NginxContent = $NginxContent.Replace("server_name inspect.example.com;", "server_name $ServerNames;")
$NginxContent = $NginxContent.Replace("return 301 https://`$host`$request_uri;", "return 301 https://`$host:${HttpsPort}`$request_uri;")
[System.IO.File]::WriteAllText($NginxConf, $NginxContent, (New-Object System.Text.UTF8Encoding($false)))

# 4. Write local restart policy override.
$PersistYaml = @"
services:
  app:
    restart: unless-stopped
  postgres:
    restart: unless-stopped
  redis:
    restart: unless-stopped
  minio:
    restart: unless-stopped
"@
[System.IO.File]::WriteAllText($PersistCompose, $PersistYaml, (New-Object System.Text.UTF8Encoding($false)))

# 5. Generate or update .env.prod (never printing secrets).
if (-not (Test-Path $EnvFile)) {
    $WpsAppSecret = "DEMO_PLACEHOLDER_SECRET"
    if (-not $SkipWpsSecretPrompt) {
        $sec = Read-Host -Prompt "Enter WPS_APP_SECRET (masked; leave blank to use placeholder for mock/offline setup)" -AsSecureString
        if ($sec.Length -gt 0) {
            $bstr = [Runtime.InteropServices.Marshal]::SecureStringToBSTR($sec)
            try {
                $WpsAppSecret = [Runtime.InteropServices.Marshal]::PtrToStringAuto($bstr)
            } finally {
                [Runtime.InteropServices.Marshal]::ZeroFreeBSTR($bstr)
            }
        }
    }

    $EnvLines = @(
        "LOG_LEVEL=INFO"
        "POSTGRES_PASSWORD=$(New-RandomSecret)"
        "REDIS_PASSWORD=$(New-RandomSecret)"
        "MINIO_IMAGE=$MinioImage"
        "MINIO_ROOT_USER=x20minioadmin"
        "MINIO_ROOT_PASSWORD=$(New-RandomSecret)"
        "S3_BUCKET=inspection"
        "S3_ACCESS_KEY_ID=x20appuser"
        "S3_SECRET_ACCESS_KEY=$(New-RandomSecret)"
        "WPS_MODE=live"
        "WPS_APP_ID=$WpsAppId"
        "WPS_REDIRECT_URI=$WpsRedirectUri"
        "WPS_APP_SECRET=$WpsAppSecret"
        "PROXY_BIND_IP=0.0.0.0"
        "PROXY_HTTP_PORT=$HttpPort"
        "PROXY_HTTPS_PORT=$HttpsPort"
        "NGINX_CONF_PATH=$($NginxConf -replace '\\', '/')"
        "NGINX_CERTS_DIR=$($CertsDir -replace '\\', '/')"
        "WPS_ROLE_MAPPING_HOST_DIR=$($RolesDir -replace '\\', '/')"
        "USE_PADDLE_OCR=$(if ($UsePaddleOcr) { 'true' } else { 'false' })"
    )
    [System.IO.File]::WriteAllLines($EnvFile, $EnvLines, (New-Object System.Text.UTF8Encoding($false)))
    Write-Host "Created $EnvFile"
} else {
    Write-Host "Reusing existing $EnvFile"
}

# Parse .env.prod into hashtable without echoing values.
$Cfg = @{}
foreach ($line in Get-Content -Path $EnvFile -Encoding UTF8) {
    if ($line -match '^\s*([^#=]+?)=(.*)$') {
        $Cfg[$matches[1].Trim()] = $matches[2].Trim()
    }
}

$ComposeArgs = @(
    "compose", "-p", "x20-prod",
    "-f", (Join-Path $RepoDir "docker-compose.yml"),
    "-f", (Join-Path $RepoDir "deploy\proxy\docker-compose.proxy.yml"),
    "-f", $PersistCompose
)
if ($UsePaddleOcr -or $Cfg["USE_PADDLE_OCR"] -eq "true") {
    $ComposeArgs += @("-f", (Join-Path $RepoDir "deploy\proxy\docker-compose.paddle.yml"))
}
if (Test-Path (Join-Path $RolesDir "roles.json")) {
    $ComposeArgs += @("-f", (Join-Path $RepoDir "deploy\proxy\docker-compose.roles.yml"))
}
$ComposeArgs += @("--env-file", $EnvFile, "--profile", "nginx")

Write-Host "Building app image..."
& docker @ComposeArgs build app

Write-Host "Starting postgres, redis, and minio..."
& docker @ComposeArgs up -d --wait postgres redis minio

Write-Host "Provisioning MinIO bucket and least-privilege app user..."
$PolicyPath = Join-Path $LocalDir ".minio_policy.json"
$PolicyJson = @"
{
  "Version": "2012-10-17",
  "Statement": [
    {
      "Effect": "Allow",
      "Action": ["s3:ListBucket", "s3:GetBucketLocation"],
      "Resource": ["arn:aws:s3:::$($Cfg['S3_BUCKET'])"]
    },
    {
      "Effect": "Allow",
      "Action": ["s3:GetObject", "s3:PutObject", "s3:DeleteObject"],
      "Resource": ["arn:aws:s3:::$($Cfg['S3_BUCKET'])/*"]
    }
  ]
}
"@
[System.IO.File]::WriteAllText($PolicyPath, $PolicyJson, (New-Object System.Text.UTF8Encoding($false)))
$McHost = "http://$($Cfg['MINIO_ROOT_USER']):$($Cfg['MINIO_ROOT_PASSWORD'])@minio:9000"
$PolicyMount = ($PolicyPath -replace '\\', '/')
& docker run --rm --network x20-prod_private -e "MC_HOST_local=$McHost" $MinioClientImage mb --ignore-existing "local/$($Cfg['S3_BUCKET'])"
& docker run --rm --network x20-prod_private -e "MC_HOST_local=$McHost" -v "${PolicyMount}:/tmp/policy.json:ro" $MinioClientImage admin policy create local x20-app-rw /tmp/policy.json
& docker run --rm --network x20-prod_private -e "MC_HOST_local=$McHost" $MinioClientImage admin user add local $Cfg['S3_ACCESS_KEY_ID'] $Cfg['S3_SECRET_ACCESS_KEY']
& docker run --rm --network x20-prod_private -e "MC_HOST_local=$McHost" $MinioClientImage admin policy attach local x20-app-rw --user $Cfg['S3_ACCESS_KEY_ID']
Remove-Item -Force -ErrorAction SilentlyContinue $PolicyPath

Write-Host "Running Alembic database migrations..."
& docker @ComposeArgs run --rm --no-deps --entrypoint python app -m alembic upgrade head

Write-Host "Starting full 5-service stack..."
& docker @ComposeArgs up -d --wait

Write-Host ""
Write-Host "Stack is running:"
Write-Host "  Local HTTPS: https://127.0.0.1:${HttpsPort}/"
if ($LanIp) {
    Write-Host "  LAN HTTPS:   https://${LanIp}:${HttpsPort}/"
}
Write-Host "  Management:  powershell -ExecutionPolicy Bypass -File deploy\windows\stack.ps1 status"
