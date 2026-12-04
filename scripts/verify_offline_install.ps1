# Stage 15 local install verification: build the exact candidate images, assemble the
# offline bundle exactly as the release workflow does, then install it into a clean
# directory through install.ps1 -Offline and assert the Compose stack becomes healthy.
#
# This is a local reproduction for development verification. It does not replace the
# Release workflow run, the published artifacts or the GitHub required checks.
#
#   pwsh -File scripts/verify_offline_install.ps1 -Port 8091 -Version 0.1.0
param(
    [int]$Port = 8091,
    [string]$Version = "0.1.0",
    [string]$WorkDir = "",
    [switch]$SkipBuild,
    [switch]$KeepArtifacts
)

$ErrorActionPreference = "Stop"
$repo = Split-Path -Parent $PSScriptRoot
. (Join-Path $PSScriptRoot 'quality_output.ps1')
$PreviousProject = $env:COMPOSE_PROJECT_NAME
$sha = (git -C $repo rev-parse HEAD).Trim()
$bundleCommon = @('docker-compose.yml', 'docker-compose.offline.yml', '.env.example',
    'install.ps1', 'install.sh', 'LICENSE', 'NOTICE')
$bundleScripts = @('release_contract.py', 'maintenance_cold_backup.py', 'upgrade_release.py', 'p0_backup_restore.py', 'evidence_context.py')
$litellmFiles = @('config.yaml', 'proxy_policy.py', 'context_budget.py', 'transport_policy.py')
$sourceInputs = @('backend', 'frontend', 'infra',
    'scripts/quality_output.ps1', 'scripts/verify_offline_install.ps1') + $bundleCommon +
    @($bundleScripts | ForEach-Object { "scripts/$_" })
git -C $repo diff --quiet HEAD -- @sourceInputs
if ($LASTEXITCODE -ne 0) { throw "Commit runtime/build inputs before verifying an exact candidate" }
$untrackedBuildInputs = @(git -C $repo ls-files --others --exclude-standard -- @sourceInputs)
if ($LASTEXITCODE -ne 0 -or $untrackedBuildInputs.Count -gt 0) {
    throw "Commit untracked build inputs before verifying an exact candidate"
}
$tag = "sha-$($sha.Substring(0, 8))"

$work = if ($WorkDir) { $WorkDir } else { Join-Path $repo "tmp\stage15-install-$tag" }
$work = if ([IO.Path]::IsPathRooted($work)) { [IO.Path]::GetFullPath($work) }
    else { [IO.Path]::GetFullPath((Join-Path $repo $work)) }
if (-not (Test-QualityOutputBoundary $repo $work)) { throw 'Offline verification output must be inside repository tmp without links.' }
$bundle = Join-Path $work "bundle"
$invocation = [guid]::NewGuid().ToString("N").Substring(0, 12)
$project = "dramaforge-install-$tag-$invocation"

Write-Host "candidate : $sha"
Write-Host "tag       : $tag"
Write-Host "work dir  : $work"
Write-Host "project   : $project on port $Port"

if (Test-Path -LiteralPath $work) { throw "Verification directory already exists; preserve it and choose a new -WorkDir: $work" }

# A fresh install must not delete a previous verification's data or evidence.
$existingContainers = @(docker ps -aq --filter "label=com.docker.compose.project=$project")
if ($LASTEXITCODE -ne 0 -or $existingContainers.Count -gt 0) { throw "Verification project already exists or could not be inspected: $project" }
$existingVolumes = @(docker volume ls -q --filter "label=com.docker.compose.project=$project")
if ($LASTEXITCODE -ne 0 -or $existingVolumes.Count -gt 0) { throw "Verification volumes already exist or could not be inspected: $project" }

$existingNetworks = @(docker network ls -q --filter "label=com.docker.compose.project=$project")
if ($LASTEXITCODE -ne 0 -or $existingNetworks.Count -gt 0) { throw "Verification network already exists: $project" }
$outputOwner = New-QualityOutput $work
$OwnStack = $false
$OwnProbe = $false
$Verified = $false
try {
New-Item -ItemType Directory -Force -Path $bundle, (Join-Path $bundle "infra\litellm") | Out-Null

$backendImage = "dramaforge-backend:$tag"
$frontendImage = "dramaforge-frontend:$tag"
$proxyImage = "dramaforge-proxy:$tag"

if (-not $SkipBuild) {
    Write-Host "`n== building the exact candidate images =="
    docker build -f backend/Dockerfile --build-arg DRAMAFORGE_SOURCE_COMMIT=$sha --build-arg DRAMAFORGE_VERSION=$Version -t $backendImage backend
    if ($LASTEXITCODE -ne 0) { throw "backend image build failed" }
    docker build -f frontend/Dockerfile --build-arg DRAMAFORGE_SOURCE_COMMIT=$sha --build-arg DRAMAFORGE_VERSION=$Version -t $frontendImage frontend
    if ($LASTEXITCODE -ne 0) { throw "frontend image build failed" }
    docker build --build-arg DRAMAFORGE_SOURCE_COMMIT=$sha --build-arg DRAMAFORGE_VERSION=$Version -t $proxyImage infra/litellm
    if ($LASTEXITCODE -ne 0) { throw "proxy image build failed" }
}

Write-Host "`n== assembling the offline bundle =="
foreach ($file in $bundleCommon) {
    Copy-Item (Join-Path $repo $file) (Join-Path $bundle $file) -Force
}
New-Item -ItemType Directory -Force (Join-Path $bundle 'scripts') | Out-Null
foreach ($file in $bundleScripts) {
    Copy-Item -LiteralPath (Join-Path $repo "scripts/$file") -Destination (Join-Path $bundle "scripts/$file")
}
New-Item -ItemType Directory -Force (Join-Path $bundle 'infra/postgres') | Out-Null
Copy-Item -LiteralPath (Join-Path $repo 'infra/postgres/init.sql') (Join-Path $bundle 'infra/postgres/init.sql')
foreach ($file in $litellmFiles) {
    Copy-Item (Join-Path $repo "infra\litellm\$file") (Join-Path $bundle "infra\litellm\$file") -Force
}

$runtimeImages = @(
    $backendImage, $frontendImage, $proxyImage,
    "pgvector/pgvector:0.8.7-pg15-bookworm", "redis:7-alpine",
    "quay.io/minio/minio:RELEASE.2024-12-18T13-15-44Z"
)
foreach ($image in $runtimeImages) {
    docker image inspect $image > $null 2>&1
    if ($LASTEXITCODE -ne 0) { throw "runtime image missing locally: $image" }
}
$imageIds = @{}
foreach ($image in @($backendImage, $frontendImage, $proxyImage)) {
    $artifact = docker image inspect --format '{{.Id}} {{index .Config.Labels "org.opencontainers.image.revision"}} {{index .Config.Labels "org.opencontainers.image.version"}}' $image
    $id, $revision, $declaredVersion = $artifact -split ' ', 3
    if ($LASTEXITCODE -ne 0 -or $id -cnotmatch '^sha256:[0-9a-f]{64}$' -or $revision -cne $sha -or $declaredVersion -cne $Version) {
        throw "Image identity does not match the exact candidate/version: $image"
    }
    $imageIds[$image] = $id
}
$backendDigest = $imageIds[$backendImage]
$frontendDigest = $imageIds[$frontendImage]
$proxyDigest = $imageIds[$proxyImage]

$headsOutput = docker run --rm --network none --pull never -v "${repo}:/workspace" -w /workspace/backend $backendDigest python -c @"
from alembic.config import Config
from alembic.script import ScriptDirectory
heads = ScriptDirectory.from_config(Config('alembic.ini')).get_heads()
print('\n'.join(heads))
"@ 2>&1
$headLines = @($headsOutput | Where-Object { $_ -match '^\S+$' -and $_ -notmatch '^\s*$' })
if (-not $headLines) { throw "migration head could not be resolved: $headsOutput" }
if ($headLines.Count -ne 1) {
    throw "release requires exactly one alembic head; found $($headLines.Count): $($headLines -join ', ')"
}
$migrationHead = $headLines[0].Trim()
Write-Host "migration head: $migrationHead"

$manifestPath = Join-Path $work "release-manifest.json"
docker run --rm --network none --pull never -v "${repo}:/workspace" -w /workspace $backendDigest python /workspace/scripts/release_contract.py manifest `
    --version $Version --source-commit $sha --migration-head $migrationHead `
    --backend-image "dramaforge-backend" --backend-tag $tag --backend-digest $backendDigest --backend-offline-id $backendDigest `
    --frontend-image "dramaforge-frontend" --frontend-tag $tag --frontend-digest $frontendDigest --frontend-offline-id $frontendDigest `
    --proxy-image "dramaforge-proxy" --proxy-tag $tag --proxy-digest $proxyDigest --proxy-offline-id $proxyDigest `
    --output-file "/workspace/$($manifestPath.Replace($repo + '\', '').Replace('\', '/'))"
if ($LASTEXITCODE -ne 0) { throw "release manifest generation failed" }
Copy-Item $manifestPath (Join-Path $bundle "release-manifest.json") -Force

$envLines = @(
    "DRAMAFORGE_VERSION=$Version",
    "DRAMAFORGE_SOURCE_COMMIT=$sha",
    "DRAMAFORGE_BACKEND_IMAGE=$backendImage",
    "DRAMAFORGE_FRONTEND_IMAGE=$frontendImage",
    "DRAMAFORGE_BACKEND_IMAGE_ID=$backendDigest",
    "DRAMAFORGE_PROXY_IMAGE=$proxyImage",
    "DRAMAFORGE_FRONTEND_IMAGE_ID=$frontendDigest",
    "DRAMAFORGE_PROXY_IMAGE_ID=$proxyDigest"
)
# BOM-free: the installer keeps the first parsed key as-is, so a BOM there hides
# DRAMAFORGE_VERSION from it.
[System.IO.File]::WriteAllText(
    (Join-Path $bundle "release.env"),
    (($envLines -join "`n") + "`n"),
    [System.Text.UTF8Encoding]::new($false)
)

Write-Host "`n== saving and compressing runtime images =="
$tarPath = Join-Path $work "images.tar"
try {
docker save -o $tarPath $runtimeImages
if ($LASTEXITCODE -ne 0) { throw "docker save failed" }
$tarBytes = (Get-Item $tarPath).Length
Write-Host "images.tar: $tarBytes bytes"
$source = [System.IO.File]::OpenRead($tarPath)
try {
$target = [System.IO.File]::Create((Join-Path $bundle "images.tar.gz"))
try {
$gzip = New-Object System.IO.Compression.GZipStream($target, [System.IO.Compression.CompressionLevel]::Optimal)
try { $source.CopyTo($gzip) } finally { $gzip.Dispose() }
} finally { $target.Dispose() }
} finally { $source.Dispose() }
} finally {
    # This invocation owns the fresh work directory; raw tar is disposable even on failure.
    if (Test-Path -LiteralPath $tarPath -PathType Leaf) { Remove-Item -LiteralPath $tarPath -Force }
}
$gzPath = Join-Path $bundle "images.tar.gz"
$gzBytes = (Get-Item $gzPath).Length
Write-Host "images.tar.gz: $gzBytes bytes"

Write-Host "`n== verifying gzip integrity by streaming the whole archive =="
$archiveBytes = 0
$archiveHash = $null
$input = [System.IO.File]::OpenRead($gzPath)
try {
    $gzip = New-Object System.IO.Compression.GZipStream($input, [System.IO.Compression.CompressionMode]::Decompress)
    try {
        $hasher = [System.Security.Cryptography.SHA256]::Create()
        $buffer = New-Object byte[] 1048576
        while (($read = $gzip.Read($buffer, 0, $buffer.Length)) -gt 0) {
            $null = $hasher.TransformBlock($buffer, 0, $read, $buffer, 0)
            $archiveBytes += $read
        }
        $null = $hasher.TransformFinalBlock(@(), 0, 0)
        $archiveHash = ([BitConverter]::ToString($hasher.Hash)).Replace("-", "").ToLower()
    } finally { $gzip.Dispose() }
} finally { $input.Dispose() }
$gzipIntegrityOk = ($archiveBytes -eq $tarBytes)
Write-Host "uncompressed: $archiveBytes bytes (tar: $tarBytes) sha256 $($archiveHash.Substring(0,16))"
if (-not $gzipIntegrityOk) { throw "images.tar.gz does not decompress to the saved tar" }

$checksums = foreach ($member in Get-ChildItem -LiteralPath $bundle -Recurse -Force -File | Sort-Object FullName) {
    $relative = $member.FullName.Substring($bundle.Length + 1).Replace('\','/')
    (Get-FileHash -Algorithm SHA256 -LiteralPath $member.FullName).Hash.ToLowerInvariant() + "  ./$relative"
}
[IO.File]::WriteAllLines((Join-Path $bundle 'BUNDLE_SHA256SUMS'), [string[]]$checksums, [Text.UTF8Encoding]::new($false))

Write-Host "`n== installing the bundle into a clean directory =="
# Render .env with the bundle's own generator (the installer does the same) but on
# this verification's port: the live board already owns 8080, and the installer
# preserves an .env that is already present.
# Render .env with the bundle's own generator. The template is copied into the
# container and redirected by file: piping it through the PowerShell pipeline
# rewrites bytes, and a container created without stdin never sees the template.
$probe = "df-env-probe-$invocation"
$existingProbe = @(docker ps -aq --filter "name=^/$probe`$")
if ($LASTEXITCODE -ne 0 -or $existingProbe.Count -gt 0) { throw "Environment rendering container already exists or could not be inspected: $probe" }
docker create --name $probe --network none --pull never $backendDigest sh -c `
    "python -m app.install_env --version $Version --source-commit $sha --backend-image $backendDigest --frontend-image $frontendDigest --proxy-image $proxyDigest < /tmp/template.env" | Out-Null
if ($LASTEXITCODE -ne 0) { throw "could not create the env rendering container" }
$OwnProbe = $true
docker cp (Join-Path $bundle ".env.example") "${probe}:/tmp/template.env"
$rendered = @(docker start -a $probe 2>&1)
$renderExit = $LASTEXITCODE
docker rm $probe | Out-Null
if ($LASTEXITCODE -eq 0) { $OwnProbe = $false }
if ($renderExit -ne 0 -or $rendered.Count -eq 0) { throw "failed to render the bundle .env: $rendered" }
# Supply local settings without an installed identity so the installer must load the archive.
$envLines = @(($rendered -split "`n") | Where-Object { $_ -notmatch '^DRAMAFORGE_SOURCE_COMMIT=' })
for ($i = 0; $i -lt $envLines.Count; $i++) {
    if ($envLines[$i] -match '^DRAMAFORGE_PORT=') { $envLines[$i] = "DRAMAFORGE_PORT=$Port" }
    elseif ($envLines[$i] -match '^DRAMAFORGE_PUBLIC_ORIGIN=') { $envLines[$i] = "DRAMAFORGE_PUBLIC_ORIGIN=http://localhost:$Port" }
}
# BOM-free: a BOM hides the first key from docker compose --env-file parsing.
[System.IO.File]::WriteAllText(
    (Join-Path $bundle ".env"),
    (($envLines -join "`n") + "`n"),
    [System.Text.UTF8Encoding]::new($false)
)
$portInEnv = (Select-String -Path (Join-Path $bundle ".env") -Pattern '^DRAMAFORGE_PORT=(.+)$').Matches.Groups[1].Value
Write-Host "install port (from .env): $portInEnv"
if ($portInEnv -ne "$Port") { throw "bundle .env did not take port $Port" }

Push-Location $bundle
try {
    # Pin the compose project so the install cannot land in a project an inherited
    # environment variable names, and so the assertion below addresses it.
    $env:COMPOSE_PROJECT_NAME = $project
    $OwnStack = $true
    # Run the installer in a child host so a failure cannot take this script down.
    if (Get-Command pwsh -ErrorAction SilentlyContinue) {
        pwsh -NoProfile -ExecutionPolicy Bypass -File (Join-Path $bundle "install.ps1") -Offline
    } else {
        powershell -NoProfile -ExecutionPolicy Bypass -File (Join-Path $bundle "install.ps1") -Offline
    }
    if ($LASTEXITCODE -ne 0) { throw "install.ps1 -Offline failed with exit $LASTEXITCODE" }
} finally {
    $env:COMPOSE_PROJECT_NAME = $PreviousProject
    Pop-Location
}

Write-Host "`n== asserting the installed stack =="
# Every service declares a readiness check, including its startup initialization.
$deadline = (Get-Date).AddMinutes(6)
$healthy = $false
$finalState = @()
$expectedServices = @(docker compose --env-file (Join-Path $bundle ".env") -f (Join-Path $bundle "docker-compose.yml") -p $project config --services)
if ($LASTEXITCODE -ne 0 -or $expectedServices.Count -eq 0) { throw "Could not resolve verification services" }
while ((Get-Date) -lt $deadline) {
    $containerIds = @(docker compose --env-file (Join-Path $bundle ".env") -f (Join-Path $bundle "docker-compose.yml") -p $project ps --all --quiet)
    if ($LASTEXITCODE -ne 0 -or @($containerIds | Where-Object { $_ -cnotmatch '^[0-9a-f]{64}$' }).Count) {
        throw "Could not identify the verification project containers"
    }
    $finalState = @()
    if ($containerIds.Count) {
        # Read only fields used for verification. Compose's display JSON also
        # carries formatted command text that is unrelated to container health.
        $fields = '{{.Id}}|{{index .Config.Labels "com.docker.compose.service"}}|{{.State.Status}}|{{with (index .State "Health")}}{{.Status}}{{end}}|{{.State.ExitCode}}'
        $stateLines = @(docker inspect --type container --format $fields @containerIds)
        if ($LASTEXITCODE -ne 0 -or $stateLines.Count -ne $containerIds.Count) {
            throw "Could not inspect the verification project containers"
        }
        $finalState = @(foreach ($line in $stateLines) {
            $parts = $line -split '\|'
            $id, $service, $state, $health, $exitCode = $parts
            if ($parts.Count -ne 5 -or $id -cnotin $containerIds -or $service -cnotmatch '^[a-zA-Z0-9_.-]+$' -or
                $state -cnotmatch '^[a-z]+$' -or $health -cnotmatch '^[a-z]*$' -or $exitCode -cnotmatch '^\d+$') {
                throw "Unexpected verification container status"
            }
            [pscustomobject]@{ ID = $id; Service = $service; State = $state; Health = $health; ExitCode = [int]$exitCode }
        })
    }
    $problems = @($expectedServices | Where-Object { $_ -notin $finalState.Service } | ForEach-Object { "missing service: $_" })
    $problems += @($finalState | Group-Object Service | Where-Object {
        $_.Count -ne 1 -or $_.Name -cnotin $expectedServices
    } | ForEach-Object { "unexpected service or replica count: $($_.Name) ($($_.Count))" })
    foreach ($row in $finalState) {
        $service = $row.Service; $state = $row.State; $health = $row.Health; $exitCode = $row.ExitCode
        if ($state -ne "running" -or $health -ne "healthy") { $problems += "$service state=$state health=$health" }
    }
    if ($finalState.Count -gt 0 -and $problems.Count -eq 0) { $healthy = $true; break }
    Start-Sleep -Seconds 10
}
$finalState | ForEach-Object { Write-Host "  $($_.Service) $($_.State) $($_.Health) $($_.ExitCode)" }
$actualImages = [ordered]@{}
foreach ($service in @('api','worker','frontend','litellm')) {
    $row = @($finalState | Where-Object { $_.Service -eq $service })
    if ($row.Count -ne 1) { throw "Could not identify the installed application container: $service" }
    $actual = docker inspect --format '{{.Image}}' $row[0].ID
    $expected = if ($service -eq 'frontend') { $frontendDigest } elseif ($service -eq 'litellm') { $proxyDigest } else { $backendDigest }
    if ($LASTEXITCODE -ne 0 -or $actual -cne $expected) { throw "Installed application image mismatch: $service" }
    $actualImages[$service] = $actual
}

$gateway = try { (Invoke-WebRequest -Uri "http://127.0.0.1:$Port/gateway-health" -UseBasicParsing -TimeoutSec 20).StatusCode } catch { "error: $_" }
$health = try { (Invoke-WebRequest -Uri "http://127.0.0.1:$Port/health" -UseBasicParsing -TimeoutSec 20).Content } catch { "error: $_" }
Write-Host "gateway-health: $gateway"
Write-Host "health: $health"
$runtimeIdentityMatches = $false
try {
    $healthIdentity = $health | ConvertFrom-Json
    $runtimeIdentityMatches = $healthIdentity.source_commit -eq $sha -and
        $healthIdentity.version -eq $Version -and $healthIdentity.env -eq "production" -and
        $healthIdentity.status -eq "ok" -and $healthIdentity.db -eq "up"
} catch { $runtimeIdentityMatches = $false }

$evidence = [ordered]@{
    candidate_sha           = $sha
    version                 = $Version
    image_tag               = $tag
    migration_head          = $migrationHead
    backend_image           = $backendImage
    proxy_image             = $proxyImage
    frontend_image          = $frontendImage
    application_image_ids   = $actualImages
    images_tar_bytes        = $tarBytes
    images_tar_gz_bytes     = $gzBytes
    gzip_integrity_ok       = $gzipIntegrityOk
    gzip_uncompressed_bytes = $archiveBytes
    gzip_uncompressed_sha256 = $archiveHash
    install_offline_exit    = 0
    compose_project         = $project
    entry_port              = $Port
    all_services_healthy    = $healthy
    runtime_identity_matches = $runtimeIdentityMatches
    gateway_health          = "$gateway"
    health                  = "$health"
    compose_state           = @($finalState)
    checked_at              = (Get-Date).ToUniversalTime().ToString("o")
}
$evidencePath = Join-Path $work "stage15-install-evidence.json"
$evidence | ConvertTo-Json -Depth 5 | Set-Content -Path $evidencePath -Encoding utf8

Write-Host "`nevidence: $evidencePath"
if (-not $healthy) { throw "installed stack did not reach a healthy state" }
if ($gateway -ne 200 -or -not $runtimeIdentityMatches) { throw "installed gateway/API identity did not match the candidate" }
$Verified = $true
} finally {
    $env:COMPOSE_PROJECT_NAME = $PreviousProject
    if ($OwnProbe) {
        docker rm -f $probe | Out-Null
        if ($LASTEXITCODE -ne 0) { throw 'Verification probe cleanup failed; output retained.' }
    }
    if ($OwnStack) {
        docker compose --env-file (Join-Path $bundle ".env") -f (Join-Path $bundle "docker-compose.yml") -p $project down --volumes --remove-orphans
        if ($LASTEXITCODE -ne 0) { throw 'Verification stack cleanup failed; output retained.' }
    }
    if ($Verified -and -not $KeepArtifacts) { Clear-QualityOutput $repo $work $outputOwner }
}
Write-Host "OFFLINE INSTALL CHECK: PASS (local candidate only)"
