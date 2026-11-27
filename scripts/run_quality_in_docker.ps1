param(
    [ValidateSet('Full', 'BackendTests', 'FrontendTests')]
    [string]$Stage = 'Full',
    [string[]]$TestArgs = @(),
    [switch]$OfflineProjectInstall,
    [switch]$KeepArtifacts,
    [string]$Candidate
)

$ErrorActionPreference = "Stop"
$PSNativeCommandUseErrorActionPreference = $false
$RepoRoot = Split-Path -Parent $PSScriptRoot
$SealedCandidate = $PSBoundParameters.ContainsKey('Candidate')
$BuildArgs = @()
if ($OfflineProjectInstall) { $BuildArgs = @('--build-arg', 'QUALITY_UV_OFFLINE=true') }
if ($Stage -eq 'Full' -and $TestArgs.Count -gt 0) {
    throw 'TestArgs is only supported for targeted test stages; Full must not be filtered.'
}
if ($Stage -ne 'Full' -and $KeepArtifacts) {
    throw 'KeepArtifacts is only supported for Full.'
}
if ($SealedCandidate -and ($Stage -ne 'Full' -or $Candidate -cnotmatch '^[a-f0-9]{40}$')) {
    throw 'Candidate is only supported for Full and requires the complete Git commit SHA.'
}

. (Join-Path $PSScriptRoot 'quality_output.ps1')

# Targeted feedback builds current source with cached locked dependencies. It
# never starts or tears down a shared Compose stack and cannot call providers.
if ($Stage -ne 'Full') {
    $target = if ($Stage -eq 'BackendTests') { 'backend' } else { 'frontend' }
    $image = "dramaforge-targeted-${target}:local"
    $imageIdFile = Join-Path ([IO.Path]::GetTempPath()) ('df-quality-' + [guid]::NewGuid().ToString('N') + '.iid')
    Push-Location $RepoRoot
    try {
        docker build -f "$target/Dockerfile.quality" -t $image --iidfile $imageIdFile @BuildArgs .
        if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
        # Bind tests to this build, even if another invocation retags the image.
        $imageId = (Get-Content -LiteralPath $imageIdFile -Raw).Trim()
        if ($imageId -notmatch '^sha256:[0-9a-f]{64}$') { throw 'Build did not produce a valid image ID.' }
        if ($target -eq 'backend') {
            if ($TestArgs.Count -eq 0) { $TestArgs = @('tests/unit', '-q') }
            docker run --rm --network none -w /workspace/backend $imageId /workspace/backend/.venv/bin/pytest @TestArgs
        } else {
            docker run --rm --network none -w /workspace/frontend $imageId npm test -- @TestArgs
        }
        exit $LASTEXITCODE
    }
    finally {
        if (Test-Path -LiteralPath $imageIdFile) { Remove-Item -LiteralPath $imageIdFile }
        Pop-Location
    }
}

$PreviousProject = $env:COMPOSE_PROJECT_NAME
$PreviousContract = $env:QUALITY_CONTRACT_DIR
$PreviousBackendImage = $env:QUALITY_BACKEND_IMAGE
$PreviousFrontendImage = $env:QUALITY_FRONTEND_IMAGE
$QualityProject = if ($PreviousProject) { $PreviousProject } else { 'df-quality-' + [guid]::NewGuid().ToString('N') }
if ($QualityProject -notmatch '^df-quality-[a-z0-9-]+$') {
    throw 'Full requires a dedicated COMPOSE_PROJECT_NAME starting with df-quality-.'
}
$QualityContractDir = if ($PreviousContract) {
    if ([IO.Path]::IsPathRooted($PreviousContract)) {
        [IO.Path]::GetFullPath($PreviousContract)
    } else {
        [IO.Path]::GetFullPath((Join-Path $RepoRoot $PreviousContract))
    }
} else {
    Join-Path $RepoRoot "tmp/quality-contract/$QualityProject"
}
$Compose = @('compose', '-f', 'docker-compose.quality.yml')
$SourceRoot = $RepoRoot
$OwnResources = $false
$FullExit = 1
$Clock = [Diagnostics.Stopwatch]::StartNew()
$Stages = [ordered]@{}
$inputKind = if ($SealedCandidate) { 'git_archive' } else { 'worktree' }
$Summary = [ordered]@{project = $QualityProject; candidate = $null; input_kind = $inputKind; image_ids = [ordered]@{};
    stage_exits = $Stages; institution_last_line = $null; end_head = $null; end_worktree_clean = $null}
$caller = Get-QualityCallerState $RepoRoot
if (-not $caller.worktree_clean) { throw 'Full requires a clean worktree (git status --porcelain is not empty).' }
$Summary.head = $caller.head
$Summary.worktree_clean = $caller.worktree_clean
$Revision = if ($SealedCandidate) { $Candidate } else { $Summary.head }
$Summary.oci_revision = $Revision

if ($SealedCandidate) {
    $resolved = [string](git -C $RepoRoot rev-parse --verify "${Candidate}^{commit}")
    if ($LASTEXITCODE -ne 0 -or $resolved -cne $Candidate) { throw 'Candidate does not identify the exact commit.' }
    $Summary.candidate = $Candidate
    if (-not (Test-QualityOutputBoundary $RepoRoot $QualityContractDir)) {
        throw 'Candidate output must stay under repository tmp without links.'
    }
}

function Complete-FullStage([string]$Name, [int]$Code) {
    $Stages[$Name] = $Code
    if ($Code -ne 0) {
        $script:FullExit = $Code
        throw "Full stage $Name failed (exit $Code)."
    }
}

function Invoke-FullCompose([string]$Name, [string[]]$Arguments, [string]$Log) {
    if ($Log) {
        $ErrorActionPreference = 'Continue'
        docker @Compose @Arguments 2>&1 | Tee-Object -FilePath $Log | Out-Host
    } else { docker @Compose @Arguments }
    $Code = $LASTEXITCODE
    if ($Name -eq 'institution_browser' -and $Log -and (Test-Path -LiteralPath $Log -PathType Leaf)) {
        $Summary.institution_last_line = Get-Content -LiteralPath $Log |
            Where-Object { $_.Trim() } | Select-Object -Last 1
    }
    Complete-FullStage $Name $Code
}

function Test-InstitutionDatabaseRole {
    $probe = @'
import json
from os import environ
import psycopg

checks = {}
for key, role in (("DATABASE_URL", "dramaforge_app"),
                  ("DIRECTOR_CHECKPOINT_DATABASE_URL", "dramaforge_director_checkpoint")):
    url = environ[key].replace("postgresql+asyncpg://", "postgresql://", 1)
    with psycopg.connect(url) as db:
        row = db.execute("""SELECT current_user, current_database(), rolsuper, rolbypassrls
                            FROM pg_roles WHERE rolname = current_user""").fetchone()
        if row != (role, "dramaforge_institution", False, False):
            raise RuntimeError("Institution database role or RLS boundary differs")
    checks[key] = {"role": row[0], "database": row[1], "superuser": row[2], "bypass_rls": row[3]}
print(json.dumps(checks))
'@
    Invoke-FullCompose 'institution_db_role' @('exec', '-T', 'institution-api-quality',
        '/workspace/backend/.venv/bin/python', '-c', $probe) (Join-Path $QualityContractDir 'institution-db-role.log')
}

$OutputOwner = $null
Push-Location $RepoRoot
try {
    # Refuse existing resources rather than tearing down another session.
    Assert-EmptyQualityProject $QualityProject
    $OutputOwner = New-QualityOutput $QualityContractDir
    if ($SealedCandidate) {
        $archive = Join-Path $QualityContractDir 'candidate-source.tar'
        $SourceRoot = Join-Path $QualityContractDir 'candidate-source'
        git -C $RepoRoot archive --format=tar --output $archive $Candidate
        Complete-FullStage 'archive' $LASTEXITCODE
        $Summary.archive_sha256 = (Get-FileHash -LiteralPath $archive -Algorithm SHA256).Hash.ToLowerInvariant()
        New-Item -ItemType Directory -Path $SourceRoot | Out-Null
        tar -xf $archive -C $SourceRoot
        Complete-FullStage 'extract' $LASTEXITCODE
        Get-QualityOutputEntries $SourceRoot | Out-Null
        if ((Test-Path -LiteralPath (Join-Path $SourceRoot '.env')) -or
            -not (Test-Path -LiteralPath (Join-Path $SourceRoot 'docker-compose.quality.yml') -PathType Leaf)) {
            throw 'Candidate must contain the quality Compose configuration and no root .env file.'
        }
        $isolatedEnv = Join-Path $QualityContractDir 'isolated.env'
        Set-Content -LiteralPath $isolatedEnv -Value '# Isolated Full quality fixtures' -Encoding ascii
        $Compose = @('compose', '--env-file', $isolatedEnv, '--project-directory', $SourceRoot,
            '-p', $QualityProject, '-f', (Join-Path $SourceRoot 'docker-compose.quality.yml'))
    }
    $env:COMPOSE_PROJECT_NAME = $QualityProject
    $env:QUALITY_CONTRACT_DIR = $QualityContractDir
    # Capture each build's immutable identity, never re-resolve a mutable tag.
    foreach ($target in @('backend', 'frontend')) {
        $iidFile = Join-Path $QualityContractDir "$target.iid"
        docker build -f "$SourceRoot/$target/Dockerfile.quality" -t "dramaforge-$target-quality:local" --iidfile $iidFile @BuildArgs --label "org.opencontainers.image.revision=$Revision" $SourceRoot
        Complete-FullStage "${target}_build" $LASTEXITCODE
        $imageId = (Get-Content -LiteralPath $iidFile -Raw).Trim()
        if ($imageId -notmatch '^sha256:[0-9a-f]{64}$') { throw 'Build did not produce a valid image ID.' }
        $Stages["${target}_image_identity"] = 1
        $identity = [string](docker image inspect --format '{{.Id}}|{{index .Config.Labels "org.opencontainers.image.revision"}}' $imageId)
        if ($LASTEXITCODE -ne 0 -or $identity -cne "$imageId|$Revision") {
            throw "The built $target image ID or OCI revision does not match the Full input."
        }
        $Stages["${target}_image_identity"] = 0
        $Summary.image_ids[$target] = $imageId
        if ($target -eq 'backend') { $env:QUALITY_BACKEND_IMAGE = $imageId }
        else { $env:QUALITY_FRONTEND_IMAGE = $imageId }
    }

    # Start the stateful test dependencies independently. Waiting for their
    # health state avoids the Windows Compose wait/abort behavior that can keep
    # a completed dependency process attached after backend-quality exits.
    Assert-EmptyQualityProject $QualityProject
    $OwnResources = $true
    if ($env:GITHUB_OUTPUT) {
        # The CI fallback receives ownership only after the last preflight check.
        Add-Content -LiteralPath $env:GITHUB_OUTPUT -Value 'cleanup_owned=true' -Encoding utf8
    }
    Invoke-FullCompose 'stateful_start' @('up', '-d', 'postgres-quality', 'redis-quality', 'minio-quality')

    $Stages.stateful_ready = 1
    foreach ($service in @("postgres-quality", "redis-quality", "minio-quality")) {
        $dependencyContainer = ([string](docker @Compose ps -q $service)).Trim()
        if ([string]::IsNullOrWhiteSpace($dependencyContainer)) {
            throw "$service container was not created"
        }
        $healthy = $false
        for ($attempt = 0; $attempt -lt 45; $attempt++) {
            $health = ([string](docker inspect --format '{{.State.Health.Status}}' $dependencyContainer 2>$null)).Trim()
            if ($health -eq "healthy") {
                $healthy = $true
                break
            }
            Start-Sleep -Seconds 1
        }
        if (-not $healthy) {
            throw "$service did not become healthy"
        }
    }
    Complete-FullStage 'stateful_ready' 0

    # Backend publishes the OpenAPI contract into the shared contract directory.
    Invoke-FullCompose 'backend_quality' @('run', '--rm', '--no-deps', 'backend-quality')

    # Frontend consumes the contract only after backend quality has completed.
    Invoke-FullCompose 'frontend_quality' @('run', '--rm', '--no-deps', 'frontend-quality')

    # Real TLS and MinIO SDK streams; isolated synthetic 256MiB fixtures.
    Invoke-FullCompose 'media_resource' @('up', '--no-build', '--abort-on-container-exit', '--exit-code-from', 'media-resource-quality', 'media-resource-quality')

    # Exercise the deployed Nginx config against a synthetic auth upstream.
    Invoke-FullCompose 'auth_gateway' @('up', '--no-build', '--abort-on-container-exit', '--exit-code-from', 'auth-gateway-integration-quality', 'auth-gateway-integration-quality')

    # The pinned official LiteLLM image is exercised without an external
    # provider; the integration fixture supplies deterministic mock models.
    Invoke-FullCompose 'litellm_integration' @('up', '--no-build', '--abort-on-container-exit', '--exit-code-from', 'litellm-integration-quality', 'litellm-quality', 'litellm-integration-quality')

    # Real application role/API/Workers, separate synthetic DB/Redis namespace,
    # and an internal-only browser network. No existing business stack is used.
    $Stages.institution_internal_network = 1
    Assert-InternalInstitutionNetwork $QualityProject
    $Stages.institution_internal_network = 0
    Invoke-FullCompose 'institution_start' @('up', '-d', '--no-build', '--wait', '--wait-timeout', '120',
        'institution-api-quality', 'institution-dispatcher-quality', 'institution-worker-default-quality',
        'institution-worker-director-quality', 'institution-worker-heavy-quality', 'institution-upstream-quality')
    Test-InstitutionDatabaseRole | Out-Host
    $institutionLog = Join-Path $QualityContractDir 'institution-browser.log'
    Invoke-FullCompose 'institution_browser' @('run', '--rm', '--no-deps', 'institution-browser-quality') $institutionLog
    $FullExit = 0
} catch {
    $Summary.error = $_.Exception.Message
    Write-Error $Summary.error -ErrorAction Continue
}
finally {
    try {
        if ($OwnResources) {
            docker @Compose down --volumes --remove-orphans
            $Stages.cleanup = $LASTEXITCODE
            $Summary.remaining_resources = Get-QualityProjectResourceCounts $QualityProject
            if (@($Summary.remaining_resources.Values | Where-Object { $_ -gt 0 }).Count) {
                throw 'Full left resources in its owned Compose project.'
            }
            if ($Stages.cleanup -ne 0) { throw "Quality resource cleanup failed (exit $($Stages.cleanup))." }
        }
    } catch {
        if ($FullExit -eq 0) { $FullExit = 1 }
        $Summary.cleanup_error = $_.Exception.Message
        Write-Error $Summary.cleanup_error -ErrorAction Continue
    } finally {
        $env:COMPOSE_PROJECT_NAME = $PreviousProject
        $env:QUALITY_CONTRACT_DIR = $PreviousContract
        $env:QUALITY_BACKEND_IMAGE = $PreviousBackendImage
        $env:QUALITY_FRONTEND_IMAGE = $PreviousFrontendImage
        Pop-Location
    }
    if ($OutputOwner) {
        try { Assert-QualityCallerUnchanged $RepoRoot $Summary }
        catch {
            if ($FullExit -eq 0) { $FullExit = 1 }
            $Summary.caller_state_error = $_.Exception.Message
            Write-Error $Summary.caller_state_error -ErrorAction Continue
        }
        try {
            if ($SealedCandidate) {
                if (-not (Test-QualityOutputBoundary $RepoRoot $QualityContractDir)) { throw 'Candidate output boundary changed.' }
                Get-QualityOutputEntries $QualityContractDir | Out-Null
                Assert-QualityOutputOwner $QualityContractDir $OutputOwner
                if (-not $OwnResources -or ($Stages.cleanup -eq 0 -and -not $Summary.Contains('cleanup_error'))) {
                    foreach ($name in 'candidate-source', 'candidate-source.tar', 'isolated.env') {
                        $path = Join-Path $QualityContractDir $name
                        if (Test-Path -LiteralPath $path) { Remove-Item -LiteralPath $path -Recurse -Force }
                    }
                }
            }
            if ($FullExit -eq 0 -and -not $KeepArtifacts) {
                Clear-QualityOutput $RepoRoot $QualityContractDir $OutputOwner @('summary.json')
            }
        } catch {
            if ($FullExit -eq 0) { $FullExit = 1 }
            $Summary.output_cleanup_error = $_.Exception.Message
            Write-Error $Summary.output_cleanup_error -ErrorAction Continue
        }
        try {
            if ($SealedCandidate -and -not (Test-QualityOutputBoundary $RepoRoot $QualityContractDir)) { throw 'Candidate output boundary changed.' }
            Assert-QualityOutputOwner $QualityContractDir $OutputOwner
            $summaryPath = Join-Path $QualityContractDir 'summary.json'
            if ((Test-Path -LiteralPath $summaryPath) -and
                ((Get-Item -LiteralPath $summaryPath -Force).Attributes -band [IO.FileAttributes]::ReparsePoint)) {
                throw 'Quality summary path has become a link.'
            }
            $Summary.elapsed_seconds = [Math]::Round($Clock.Elapsed.TotalSeconds, 2)
            $Summary.exit = $FullExit
            $Summary | ConvertTo-Json -Depth 5 | Set-Content -LiteralPath $summaryPath -Encoding utf8
        } catch {
            if ($FullExit -eq 0) { $FullExit = 1 }
            Write-Error $_.Exception.Message -ErrorAction Continue
        }
    }
}
exit $FullExit
