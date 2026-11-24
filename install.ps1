[CmdletBinding()]
param(
    [switch]$Offline,
    [string]$UpgradeConfig = $env:DRAMAFORGE_UPGRADE_CONFIG,
    [switch]$OpenNormal
)

$ErrorActionPreference = 'Stop'
$root = Split-Path -Parent $MyInvocation.MyCommand.Path
if ($UpgradeConfig) { $UpgradeConfig = (Resolve-Path -LiteralPath $UpgradeConfig).Path }
Set-Location -LiteralPath $root

if (-not (Get-Command docker -ErrorAction SilentlyContinue)) {
    throw 'Docker with Compose v2 is required.'
}
docker compose version | Out-Null
if ($LASTEXITCODE -ne 0) { throw 'Docker Compose v2 is required.' }

$inventory = Join-Path $root 'BUNDLE_SHA256SUMS'
$verified = @{}
foreach ($entry in [IO.File]::ReadLines($inventory)) {
    if ($entry -cnotmatch '^([a-f0-9]{64})  \./([A-Za-z0-9_.-]+(?:/[A-Za-z0-9_.-]+)*)$') {
        throw 'Invalid release bundle checksum entry.'
    }
    $hash, $relative = $Matches[1], $Matches[2]
    if ($relative.Split('/') -contains '..' -or $verified.ContainsKey($relative)) {
        throw 'Invalid release bundle path.'
    }
    if ((Get-FileHash -Algorithm SHA256 -LiteralPath (Join-Path $root $relative)).Hash -ne $hash) {
        throw "Release bundle checksum mismatch: $relative"
    }
    $verified[$relative] = $true
}
$requiredFiles = @('release.env', 'release-manifest.json', '.env.example', 'docker-compose.yml',
    'scripts/maintenance_cold_backup.py', 'scripts/upgrade_release.py', 'scripts/p0_backup_restore.py', 'scripts/evidence_context.py',
    'infra/litellm/config.yaml','infra/litellm/proxy_policy.py','infra/litellm/transport_policy.py','infra/litellm/bootstrap_keys.py')
if ($Offline) { $requiredFiles += @('images.tar.gz', 'docker-compose.offline.yml') }
foreach ($file in $requiredFiles) {
    if (!$verified.ContainsKey($file)) { throw "Missing release checksum: $file" }
}

$releaseFile = Join-Path $root 'release.env'
if (-not (Test-Path -LiteralPath $releaseFile -PathType Leaf)) {
    throw 'release.env is missing. Use a complete DramaForge release bundle.'
}
$release = @{}
foreach ($line in Get-Content -LiteralPath $releaseFile -Encoding utf8) {
    if ($line -match '^([^#=]+)=(.*)$') { $release[$Matches[1]] = $Matches[2] }
}
foreach ($name in 'DRAMAFORGE_VERSION','DRAMAFORGE_SOURCE_COMMIT','DRAMAFORGE_BACKEND_IMAGE','DRAMAFORGE_FRONTEND_IMAGE') {
    if ([string]::IsNullOrWhiteSpace($release[$name])) { throw "release.env is missing $name" }
}
if ($release['DRAMAFORGE_SOURCE_COMMIT'] -notmatch '^[0-9a-f]{40}$') {
    throw 'release.env has an invalid source commit.'
}

$envFile = Join-Path $root '.env'
$changedRelease = $false
$preconfigured = $false
$fileProject = $null
$needsRecovery = $false
$journal = Join-Path $root '.dramaforge-upgrade.json'
if (Test-Path -LiteralPath $journal) {
    $needsRecovery = (Get-Content -Raw -LiteralPath $journal | ConvertFrom-Json).phase -cne 'normal'
}
if (Test-Path -LiteralPath $envFile -PathType Leaf) {
    $installed = @{}
    foreach ($line in [IO.File]::ReadLines($envFile)) {
        if ($line -match '^(DRAMAFORGE_(?:VERSION|SOURCE_COMMIT|BACKEND_IMAGE|FRONTEND_IMAGE))=(.*)$') {
            $installed[$Matches[1]] = $Matches[2]
        }
        if ($line -match '^RUNTIME_ADMISSION_MODE=(.*)$' -and $Matches[1] -cne 'normal') {
            $needsRecovery = $true
        }
        if ($line -match '^COMPOSE_PROJECT_NAME=(.*)$') { $fileProject = $Matches[1] }
    }
    foreach ($field in 'DRAMAFORGE_VERSION','DRAMAFORGE_SOURCE_COMMIT','DRAMAFORGE_BACKEND_IMAGE','DRAMAFORGE_FRONTEND_IMAGE') {
        if ($installed[$field] -cne $release[$field]) { $changedRelease = $true }
    }
    if (!$installed['DRAMAFORGE_SOURCE_COMMIT']) {
        $preconfigured = $true
        $changedRelease = $false
    }
}
if ($changedRelease -or $needsRecovery -or $UpgradeConfig -or $OpenNormal) {
    if (!$UpgradeConfig) {
        throw 'Supply -UpgradeConfig with the backup and empty restore targets before changing this installation.'
    }
    $argsUpgrade = @('scripts/upgrade_release.py', '--root', $root, '--config', $UpgradeConfig)
    if ($Offline) { $argsUpgrade += '--offline' }
    if ($OpenNormal) { $argsUpgrade += '--open-normal' }
    if (Get-Command py -ErrorAction SilentlyContinue) { & py -3 @argsUpgrade }
    else { & python3 @argsUpgrade }
    exit $LASTEXITCODE
}

if ($preconfigured -or -not (Test-Path -LiteralPath $envFile)) {
    $project = $env:COMPOSE_PROJECT_NAME
    if (!$project) { $project = $fileProject }
    if (!$project) {
        $nameLine = Select-String -LiteralPath (Join-Path $root 'docker-compose.yml') -Pattern '^name: ([a-z0-9][a-z0-9_-]*)$'
        if (!$nameLine) { throw 'Cannot identify the installation project.' }
        $project = $nameLine.Matches[0].Groups[1].Value
    }
    if ($project -cnotmatch '^[a-z0-9][a-z0-9_-]*$') { throw 'Invalid Compose project name.' }
    $filter = "label=com.docker.compose.project=$project"
    $existing = @(docker ps --all --quiet --filter $filter)
    if ($LASTEXITCODE -ne 0) { throw 'Cannot check existing deployment containers.' }
    $existing += @(docker volume ls --quiet --filter $filter)
    if ($LASTEXITCODE -ne 0 -or $existing.Count) {
        throw 'Existing deployment state requires its original .env before installation.'
    }
}

$releaseFields = @('DRAMAFORGE_VERSION','DRAMAFORGE_SOURCE_COMMIT','DRAMAFORGE_BACKEND_IMAGE','DRAMAFORGE_FRONTEND_IMAGE')
$previousEnvironment = @{}
foreach ($field in $releaseFields) { $previousEnvironment[$field] = [Environment]::GetEnvironmentVariable($field) }
try {
    foreach ($field in $releaseFields) { [Environment]::SetEnvironmentVariable($field, $release[$field]) }
    if ($Offline) {
        $imageArchive = Join-Path $root 'images.tar.gz'
        if (-not (Test-Path -LiteralPath $imageArchive -PathType Leaf)) {
            throw 'images.tar.gz is missing. Use the complete offline release bundle.'
        }
        docker load --input $imageArchive
        if ($LASTEXITCODE -ne 0) { throw 'Failed to import offline release images.' }
    }

    foreach ($name in 'DRAMAFORGE_BACKEND_IMAGE','DRAMAFORGE_FRONTEND_IMAGE') {
        if (-not $Offline) {
            docker pull $release[$name]
            if ($LASTEXITCODE -ne 0) { throw "Failed to pull release image: $name" }
        }
        $artifact = docker image inspect --format '{{index .Config.Labels "org.opencontainers.image.revision"}} {{index .Config.Labels "org.opencontainers.image.version"}}' $release[$name]
        if ($LASTEXITCODE -ne 0 -or $artifact -cne ($release['DRAMAFORGE_SOURCE_COMMIT'] + ' ' + $release['DRAMAFORGE_VERSION'])) {
            throw "Application image identity does not match release.env: $name"
        }
    }
    if ($preconfigured) {
        $lines = [Collections.Generic.List[string]]::new()
        foreach ($line in [IO.File]::ReadLines($envFile)) {
            if (($line -split '=',2)[0] -notin $releaseFields) { $lines.Add($line) }
        }
        foreach ($field in $releaseFields) { $lines.Add("$field=$($release[$field])") }
        $staged = Join-Path $root ('.env.installing.' + [guid]::NewGuid().ToString('N'))
        try {
            [IO.File]::WriteAllLines($staged, $lines, [Text.UTF8Encoding]::new($false))
            [IO.File]::Replace($staged, $envFile, [NullString]::Value)
        } finally {
            if ([IO.File]::Exists($staged)) { [IO.File]::Delete($staged) }
        }
    }
    if (-not (Test-Path -LiteralPath $envFile)) {
        $template = Get-Content -LiteralPath (Join-Path $root '.env.example') -Raw -Encoding utf8
        $rendered = $template | docker run --rm -i $release['DRAMAFORGE_BACKEND_IMAGE'] `
            python -m app.install_env `
            --version $release['DRAMAFORGE_VERSION'] `
            --source-commit $release['DRAMAFORGE_SOURCE_COMMIT'] `
            --backend-image $release['DRAMAFORGE_BACKEND_IMAGE'] `
            --frontend-image $release['DRAMAFORGE_FRONTEND_IMAGE']
        if ($LASTEXITCODE -ne 0) { throw 'Failed to initialize .env.' }
        $staged = Join-Path $root ('.env.installing.' + [guid]::NewGuid().ToString('N'))
        try {
            [IO.File]::WriteAllText($staged, ($rendered -join "`n") + "`n", [Text.UTF8Encoding]::new($false))
            [IO.File]::Move($staged, $envFile)
        } finally {
            if ([IO.File]::Exists($staged)) { [IO.File]::Delete($staged) }
        }
    }

    $composeArgs = @('--env-file', $envFile, '-f', 'docker-compose.yml')
    if ($Offline) {
        $composeArgs += @('-f', 'docker-compose.offline.yml')
    } else {
        docker compose @composeArgs pull
        if ($LASTEXITCODE -ne 0) { throw 'Failed to pull release images.' }
    }
    docker compose @composeArgs up -d --no-build
    if ($LASTEXITCODE -ne 0) { throw 'DramaForge failed to start.' }
    # Bootstrap jobs exit successfully; Compose --wait must only watch daemons.
    foreach ($initService in @('migrate', 'database-bootstrap', 'litellm-bootstrap')) {
        $initContainers = @(docker compose @composeArgs ps --all -q $initService)
        if ($LASTEXITCODE -ne 0 -or $initContainers.Count -ne 1 -or
            [string]::IsNullOrWhiteSpace($initContainers[0])) {
            throw "Could not identify initialization container: $initService"
        }
        $initialized = $false
        for ($attempt = 0; $attempt -lt 180; $attempt++) {
            $initState = docker inspect --format '{{.State.Status}}:{{.State.ExitCode}}' $initContainers[0]
            if ($LASTEXITCODE -ne 0) { throw "Could not inspect initialization: $initService" }
            if ($initState -eq 'exited:0') { $initialized = $true; break }
            if ($initState -match '^(exited|dead):') { throw "Initialization failed: $initService ($initState)" }
            Start-Sleep -Seconds 1
        }
        if (-not $initialized) { throw "Initialization timed out: $initService" }
    }
    $daemonServices = @(docker compose @composeArgs config --services | Where-Object {
        $_ -notin @('migrate', 'database-bootstrap', 'litellm-bootstrap')
    })
    if ($LASTEXITCODE -ne 0 -or $daemonServices.Count -eq 0) {
        throw 'Could not resolve DramaForge runtime services.'
    }
    docker compose @composeArgs up -d --no-build --no-deps --no-recreate --wait --wait-timeout 180 @daemonServices
    if ($LASTEXITCODE -ne 0) { throw 'DramaForge runtime services did not become healthy.' }
    $port = '8080'
    foreach ($line in Get-Content -LiteralPath $envFile -Encoding utf8) {
        if ($line -match '^DRAMAFORGE_PORT=(.+)$') { $port = $Matches[1] }
    }
    Write-Host "DramaForge is ready at http://localhost:$port"
} finally {
    foreach ($field in $releaseFields) { [Environment]::SetEnvironmentVariable($field, $previousEnvironment[$field]) }
}
