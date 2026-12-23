# Stage 15 local install verification: build the exact candidate images, assemble the
# offline bundle exactly as the release workflow does, then install it into a clean
# directory through install.ps1 -Offline and assert the Compose stack becomes healthy.
#
# This is a local reproduction for development verification. It does not replace the
# Release workflow run, the published artifacts or the GitHub required checks.
#
#   pwsh -File scripts/verify_offline_install.ps1 -Version 0.1.0 -KeepArtifacts
param(
    [int]$Port,
    [string]$Version = "0.1.0",
    [string]$WorkDir = "",
    [switch]$SkipBuild,
    [switch]$KeepArtifacts
)

$ErrorActionPreference = "Stop"
$PSNativeCommandUseErrorActionPreference = $false

function Get-OfflineEnvironmentProbe([scriptblock]$Read) {
    try { @{ status = 'observed'; value = & $Read } }
    catch { @{ status = 'unavailable'; reason = $_.Exception.Message } }
}

function Read-OfflineHttp([string]$Uri) {
    try {
        $response = Invoke-WebRequest -Uri $Uri -UseBasicParsing -TimeoutSec 20 -MaximumRedirection 0
        @{ status = [int]$response.StatusCode; content = $response.Content }
    } catch {
        if ($_.Exception.Response) { return @{ status = [int]$_.Exception.Response.StatusCode } }
        @{ status = $null; reason = $_.Exception.Message }
    }
}

function Test-OfflineResponseFields($Response, [Collections.IDictionary]$Expected) {
    if ($null -eq $Response.status) { return $null }
    if ($Response.status -ne 200) { return $false }
    try { $body = $Response.content | ConvertFrom-Json }
    catch { return $false }
    if ($null -eq $body) { return $false }
    foreach ($name in $Expected.Keys) {
        $property = $body.PSObject.Properties[$name]
        if ($null -eq $property -or $null -eq $property.Value -or
            $property.Value.GetType() -ne $Expected[$name].GetType() -or $property.Value -cne $Expected[$name]) {
            return $false
        }
    }
    return $true
}

function Get-OfflineComposeState([string]$BundlePath, [string]$ProjectName) {
    $containerIds = @(docker compose --env-file (Join-Path $BundlePath '.env') -f (Join-Path $BundlePath 'docker-compose.yml') -p $ProjectName ps --all --quiet)
    if ($LASTEXITCODE -ne 0 -or @($containerIds | Where-Object { $_ -cnotmatch '^[0-9a-f]{64}$' }).Count) {
        throw 'Could not identify the verification project containers.'
    }
    if (-not $containerIds.Count) { return }

    # Inspect only verification fields and confirm each container belongs to this project.
    $fields = '{{.Id}}|{{index .Config.Labels "com.docker.compose.project"}}|{{index .Config.Labels "com.docker.compose.service"}}|{{.Image}}|{{.State.Status}}|{{with (index .State "Health")}}{{.Status}}{{end}}|{{.State.ExitCode}}|{{.State.OOMKilled}}|{{if .State.Error}}true{{else}}false{{end}}'
    $lines = @(docker inspect --type container --format $fields @containerIds)
    if ($LASTEXITCODE -ne 0 -or $lines.Count -ne $containerIds.Count) {
        throw 'Could not inspect the verification project containers.'
    }
    $rows = foreach ($line in $lines) {
        $parts = $line -split '\|'
        $id, $owner, $service, $image, $state, $health, $exitCode, $oom, $engineError = $parts
        if ($parts.Count -ne 9 -or $id -cnotin $containerIds -or $owner -cne $ProjectName -or
            $service -cnotmatch '^[a-zA-Z0-9_.-]+$' -or $image -cnotmatch '^sha256:[0-9a-f]{64}$' -or
            $state -cnotmatch '^[a-z]+$' -or $health -cnotmatch '^[a-z]*$' -or $exitCode -cnotmatch '^\d+$' -or
            $oom -cnotin @('true', 'false') -or $engineError -cnotin @('true', 'false')) {
            throw 'Unexpected verification container status.'
        }
        [pscustomobject]@{
            ID = $id; Service = $service; Image = $image; State = $state; Health = $health
            ExitCode = [int]$exitCode; OOMKilled = $oom -ceq 'true'; EngineError = $engineError -ceq 'true'
        }
    }
    return $rows
}

function Read-OfflineInstallerFailure([string]$BundlePath, [string]$ProjectName, [Collections.IDictionary]$Evidence) {
    try { $Evidence.compose_state = @(Get-OfflineComposeState $BundlePath $ProjectName) }
    catch {
        $Evidence.compose_state_error = $_.Exception.Message
        return
    }
    $environmentFailure = @($Evidence.compose_state | Where-Object {
        $_.OOMKilled -or $_.EngineError -or $_.ExitCode -in @(137, 143)
    })
    if ($environmentFailure.Count) { return }

    $failed = @($Evidence.compose_state | Where-Object {
        $Evidence.expected_image_ids[$_.Service] -ceq $_.Image -and
            ($_.Health -eq 'unhealthy' -or $_.State -in @('exited', 'restarting'))
    })
    if ($failed.Count) { $Evidence.product_checks.service_health = $false }
}

function Write-OfflineEvidence([Collections.IDictionary]$Evidence, [string]$Path) {
    $contractResults = @($Evidence.product_checks.Values)
    $Evidence.outcome = if ($false -in $contractResults) { 'failed' }
        elseif ($contractResults.Count -eq 0 -or $null -in $contractResults -or $Evidence.error) { 'inconclusive' }
        else { 'passed' }
    $Evidence | ConvertTo-Json -Depth 8 | Set-Content -LiteralPath $Path -Encoding utf8
    Write-Host "OFFLINE INSTALL CHECK: $($Evidence.outcome) (local candidate only)"
    Write-Host "Evidence: $Path"
    foreach ($name in $Evidence.environment_probes.Keys) {
        Write-Host "  $name $($Evidence.environment_probes[$name] | ConvertTo-Json -Depth 4 -Compress)"
    }
}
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
Write-Host "project   : $project"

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
$evidencePath = Join-Path $work 'stage15-install-evidence.json'
$evidence = [ordered]@{
    candidate_sha = $sha
    version = $Version
    compose_project = $project
    checked_at = (Get-Date).ToUniversalTime().ToString('o')
    product_checks = [ordered]@{}
    environment_probes = [ordered]@{}
    error = $null
}
$probes = [ordered]@{
    memory = Get-OfflineEnvironmentProbe {
        $bytes = [string](docker info --format '{{.MemTotal}}' 2>$null)
        if ($LASTEXITCODE -ne 0 -or $bytes -notmatch '^\d+$') { throw 'Docker daemon memory capacity unavailable.' }
        @{ docker_total_bytes = [long]$bytes }
    }
    disk = Get-OfflineEnvironmentProbe {
        $drive = [IO.DriveInfo]::new([IO.Path]::GetPathRoot($work))
        @{ workspace_free_bytes = $drive.AvailableFreeSpace }
    }
    docker_version = Get-OfflineEnvironmentProbe {
        $version = [string](docker version --format '{{.Server.Version}}' 2>$null)
        if ($LASTEXITCODE -ne 0 -or -not $version) { throw 'Docker daemon version unavailable.' }
        $version
    }
    network = @{ status = 'not_run' }
}
$evidence.environment_probes = $probes
try {
New-Item -ItemType Directory -Force -Path $bundle, (Join-Path $bundle "infra\litellm") | Out-Null

$backendImage = "dramaforge-backend:$tag"
$frontendImage = "dramaforge-frontend:$tag"
$proxyImage = "dramaforge-proxy:$tag"

if (-not $SkipBuild) {
    Write-Host "`n== building the exact candidate images =="
    docker build -f (Join-Path $repo 'backend/Dockerfile') --build-arg DRAMAFORGE_SOURCE_COMMIT=$sha --build-arg DRAMAFORGE_VERSION=$Version -t $backendImage (Join-Path $repo 'backend')
    if ($LASTEXITCODE -ne 0) { throw "backend image build failed" }
    docker build -f (Join-Path $repo 'frontend/Dockerfile') --build-arg DRAMAFORGE_SOURCE_COMMIT=$sha --build-arg DRAMAFORGE_VERSION=$Version -t $frontendImage (Join-Path $repo 'frontend')
    if ($LASTEXITCODE -ne 0) { throw "frontend image build failed" }
    docker build --build-arg DRAMAFORGE_SOURCE_COMMIT=$sha --build-arg DRAMAFORGE_VERSION=$Version -t $proxyImage (Join-Path $repo 'infra/litellm')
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
if ($LASTEXITCODE -ne 0 -or -not $headLines) { throw "migration head could not be resolved: $headsOutput" }
if ($headLines.Count -ne 1) {
    throw "release requires exactly one alembic head; found $($headLines.Count): $($headLines -join ', ')"
}
$migrationHead = $headLines[0].Trim()
Write-Host "migration head: $migrationHead"

$manifestPath = Join-Path $bundle "release-manifest.json"
$containerBundle = '/workspace/' + $bundle.Substring($repo.Length + 1).Replace('\', '/')
docker run --rm --network none --pull never -v "${repo}:/workspace" -w /workspace $backendDigest python /workspace/scripts/release_contract.py manifest `
    --version $Version --source-commit $sha --migration-head $migrationHead `
    --backend-image "dramaforge-backend" --backend-tag $tag --backend-digest $backendDigest --backend-offline-id $backendDigest `
    --frontend-image "dramaforge-frontend" --frontend-tag $tag --frontend-digest $frontendDigest --frontend-offline-id $frontendDigest `
    --proxy-image "dramaforge-proxy" --proxy-tag $tag --proxy-digest $proxyDigest --proxy-offline-id $proxyDigest `
    --output-file "$containerBundle/release-manifest.json"
if ($LASTEXITCODE -ne 0) { throw "release manifest generation failed" }
$manifest = Get-Content -LiteralPath $manifestPath -Raw | ConvertFrom-Json
$fixture = $manifest.offline_fixture
$checks = $evidence.product_checks
foreach ($name in $fixture.contract) { $checks[$name] = $null }
if ($PSBoundParameters.ContainsKey('Port') -and $Port -ne $fixture.inputs.entry_port) {
    throw "Offline fixture requires port $($fixture.inputs.entry_port)."
}
$Port = $fixture.inputs.entry_port
$bindAddress = $fixture.inputs.bind_address
$evidence.entry_port = $Port
$evidence.image_tag = $tag
$evidence.migration_head = $migrationHead
$evidence.expected_image_ids = @{
    api = $manifest.images.backend.offline_id; worker = $manifest.images.backend.offline_id
    frontend = $manifest.images.frontend.offline_id; litellm = $manifest.images.proxy.offline_id
}
$evidence.environment_probes = [ordered]@{}
foreach ($name in $fixture.probe) { $evidence.environment_probes[$name] = $probes[$name] }
$evidence.environment_probes.network = Get-OfflineEnvironmentProbe {
    $listeners = [Net.NetworkInformation.IPGlobalProperties]::GetIPGlobalProperties().GetActiveTcpListeners()
    @{ host_listeners_on_fixture_port = @($listeners | Where-Object Port -eq $Port | ForEach-Object { $_.ToString() }) }
}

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

$bundleCheckOutput = docker run --rm --network none --pull never -v "${bundle}:/release:ro" $backendDigest `
    python /release/scripts/release_contract.py check-bundle --root /release --offline 2>&1
$bundleCheckExit = $LASTEXITCODE
if ($bundleCheckExit -eq 0) { $checks.bundle_identity = $true }
elseif ($bundleCheckExit -eq 2 -and "$bundleCheckOutput" -match 'release contract failed:') { $checks.bundle_identity = $false }
if ($bundleCheckExit -ne 0) { throw "Bundle identity verification failed: $bundleCheckOutput" }

Write-Host "`n== saving and compressing runtime images =="
$tarPath = Join-Path $work "images.tar"
try {
docker save -o $tarPath $runtimeImages
if ($LASTEXITCODE -ne 0) { throw "docker save failed" }
$tarBytes = (Get-Item $tarPath).Length
$tarHash = (Get-FileHash -Algorithm SHA256 -LiteralPath $tarPath).Hash.ToLowerInvariant()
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
$checks.archive_integrity = $archiveBytes -eq $tarBytes -and $archiveHash -ceq $tarHash
$evidence.archive = @{ compressed_bytes = $gzBytes; uncompressed_bytes = $archiveBytes; uncompressed_sha256 = $archiveHash }
Write-Host "uncompressed: $archiveBytes bytes (tar: $tarBytes) sha256 $($archiveHash.Substring(0,16))"
if (-not $checks.archive_integrity) { throw "images.tar.gz does not decompress to the saved tar" }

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
    elseif ($envLines[$i] -match '^DRAMAFORGE_BIND_ADDRESS=') { $envLines[$i] = "DRAMAFORGE_BIND_ADDRESS=$bindAddress" }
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
if ($portInEnv -ne "$Port") {
    $checks.entry_port = $false
    throw "bundle .env did not take port $Port"
}

Push-Location $bundle
try {
    # Pin the compose project so the install cannot land in a project an inherited
    # environment variable names, and so the assertion below addresses it.
    $env:COMPOSE_PROJECT_NAME = $project
    $previousBindAddress = $env:DRAMAFORGE_BIND_ADDRESS
    $previousPort = $env:DRAMAFORGE_PORT
    $previousPublicOrigin = $env:DRAMAFORGE_PUBLIC_ORIGIN
    $previousUpgradeConfig = $env:DRAMAFORGE_UPGRADE_CONFIG
    $env:DRAMAFORGE_BIND_ADDRESS = $bindAddress
    $env:DRAMAFORGE_PORT = "$Port"
    $env:DRAMAFORGE_PUBLIC_ORIGIN = "http://localhost:$Port"
    $env:DRAMAFORGE_UPGRADE_CONFIG = $null
    $OwnStack = $true
    # Run the installer in a child host so a failure cannot take this script down.
    if (Get-Command pwsh -ErrorAction SilentlyContinue) {
        pwsh -NoProfile -ExecutionPolicy Bypass -File (Join-Path $bundle "install.ps1") -Offline
    } else {
        powershell -NoProfile -ExecutionPolicy Bypass -File (Join-Path $bundle "install.ps1") -Offline
    }
    $evidence.install_offline_exit = $LASTEXITCODE
    if ($evidence.install_offline_exit -ne 0) {
        Read-OfflineInstallerFailure $bundle $project $evidence
        throw "install.ps1 -Offline failed with exit $($evidence.install_offline_exit)"
    }
} finally {
    $env:COMPOSE_PROJECT_NAME = $PreviousProject
    $env:DRAMAFORGE_BIND_ADDRESS = $previousBindAddress
    $env:DRAMAFORGE_PORT = $previousPort
    $env:DRAMAFORGE_PUBLIC_ORIGIN = $previousPublicOrigin
    $env:DRAMAFORGE_UPGRADE_CONFIG = $previousUpgradeConfig
    Pop-Location
}

Write-Host "`n== asserting the installed stack =="
# Every service declares a readiness check, including its startup initialization.
$deadline = (Get-Date).AddMinutes(6)
$healthy = $false
$finalState = @()
$expectedServices = @($fixture.inputs.services)
while ((Get-Date) -lt $deadline) {
    $finalState = @(Get-OfflineComposeState $bundle $project)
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
$evidence.compose_state = @($finalState)
$checks.service_health = $healthy
$finalState | ForEach-Object { Write-Host "  $($_.Service) $($_.State) $($_.Health) $($_.ExitCode)" }
if (-not $healthy) { throw 'Installed stack did not reach a healthy state.' }

$binding = [string](docker compose --env-file (Join-Path $bundle '.env') -f (Join-Path $bundle 'docker-compose.yml') -p $project port frontend 8080)
if ($LASTEXITCODE -ne 0) { throw 'Could not inspect the installed gateway binding.' }
$checks.entry_port = $binding -ceq "${bindAddress}:$Port"
if (-not $checks.entry_port) { throw "Installed gateway binding differs from the fixture: $binding" }

$actualImages = [ordered]@{}
$evidence.application_image_ids = $actualImages
foreach ($service in $evidence.expected_image_ids.Keys) {
    $row = @($finalState | Where-Object { $_.Service -eq $service })
    if ($row.Count -ne 1) {
        $checks.installed_image_identity = $false
        throw "Could not identify installed application service: $service"
    }
    $actual = $row[0].Image
    $expected = $evidence.expected_image_ids[$service]
    $actualImages[$service] = $actual
    if ($actual -cne $expected) {
        $checks.installed_image_identity = $false
        throw "Installed application image mismatch: $service"
    }
}
$checks.installed_image_identity = $true

$baseUrl = "http://${bindAddress}:$Port"
$gateway = Read-OfflineHttp "$baseUrl/gateway-health"
$health = Read-OfflineHttp "$baseUrl/health"
$bootstrap = Read-OfflineHttp "$baseUrl/api/v1/auth/bootstrap-status"
$evidence.environment_probes.network.http = @{ gateway = $gateway.status; health = $health.status; bootstrap = $bootstrap.status }
$evidence.environment_probes.network.http_errors = @(@($gateway.reason, $health.reason, $bootstrap.reason) | Where-Object { $_ })
$identityMatches = Test-OfflineResponseFields $health @{
    source_commit = $sha; version = $Version; migration_head = $migrationHead; env = 'production'; status = 'ok'; db = 'up'
}
if (($null -ne $gateway.status -and $gateway.status -ne 200) -or $identityMatches -eq $false) { $checks.runtime_identity = $false }
elseif ($gateway.status -eq 200 -and $identityMatches -eq $true) { $checks.runtime_identity = $true }
$seed = [ordered]@{}
foreach ($property in $fixture.inputs.bootstrap_status.PSObject.Properties) { $seed[$property.Name] = $property.Value }
$checks.bootstrap_seed = Test-OfflineResponseFields $bootstrap $seed
Write-OfflineEvidence $evidence $evidencePath
$Verified = $evidence.outcome -eq 'passed'
} catch {
    $evidence.error = $_.Exception.Message
    Write-OfflineEvidence $evidence $evidencePath
    throw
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
if (-not $Verified) { exit 1 }
