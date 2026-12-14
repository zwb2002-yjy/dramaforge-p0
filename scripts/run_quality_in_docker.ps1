#Requires -Version 7.0

param(
    [ValidateSet('Full', 'BackendTests', 'FrontendTests', 'DirectorSmoke')]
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
if ($Stage -in @('Full', 'DirectorSmoke') -and $TestArgs.Count -gt 0) {
    throw 'TestArgs is only supported for BackendTests and FrontendTests.'
}
if ($Stage -ne 'Full' -and $KeepArtifacts) {
    throw 'KeepArtifacts is only supported for Full.'
}
if ($SealedCandidate -and ($Stage -ne 'Full' -or $Candidate -cnotmatch '^[a-f0-9]{40}$')) {
    throw 'Candidate is only supported for Full and requires the complete Git commit SHA.'
}

. (Join-Path $PSScriptRoot 'quality_output.ps1')
. (Join-Path $PSScriptRoot 'quality_browser.ps1')

# Targeted feedback builds current source with cached locked dependencies. It
# never starts or tears down a shared Compose stack and cannot call providers.
function Invoke-TargetedQuality([string]$Target, [string[]]$Command) {
    $image = "dramaforge-targeted-${Target}:local"
    $imageIdFile = Join-Path ([IO.Path]::GetTempPath()) ('df-quality-' + [guid]::NewGuid().ToString('N') + '.iid')
    Push-Location $RepoRoot
    try {
        docker build -f "$Target/Dockerfile.quality" -t $image --iidfile $imageIdFile @BuildArgs .
        if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
        # Bind tests to this build, even if another invocation retags the image.
        $imageId = (Get-Content -LiteralPath $imageIdFile -Raw).Trim()
        if ($imageId -notmatch '^sha256:[0-9a-f]{64}$') { throw 'Build did not produce a valid image ID.' }
        docker run --rm --init --network none -w "/workspace/$Target" $imageId @Command
    }
    finally {
        if (Test-Path -LiteralPath $imageIdFile) { Remove-Item -LiteralPath $imageIdFile }
        Pop-Location
    }
}

if ($Stage -eq 'DirectorSmoke') {
    Invoke-TargetedQuality 'backend' @(
        '/workspace/backend/.venv/bin/pytest', '-q',
        'tests/unit/test_director_agent_harness.py',
        'tests/unit/test_director_agent_service.py',
        'tests/unit/test_director_agent_skills.py',
        'tests/unit/test_director_agent_tools.py'
    )
    if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
    Invoke-TargetedQuality 'frontend' @(
        'npm', 'run', 'test:e2e', '--', '--project=chromium',
        'delivery-goals.spec.ts', 'navigation-ia.spec.ts'
    )
    exit $LASTEXITCODE
}
if ($Stage -eq 'BackendTests') {
    if ($TestArgs.Count -eq 0) { $TestArgs = @('tests/unit', '-q') }
    Invoke-TargetedQuality 'backend' (@('/workspace/backend/.venv/bin/pytest') + $TestArgs)
    exit $LASTEXITCODE
}
if ($Stage -eq 'FrontendTests') {
    Invoke-TargetedQuality 'frontend' (@('npm', 'test', '--') + $TestArgs)
    exit $LASTEXITCODE
}

$PreviousProject = $env:COMPOSE_PROJECT_NAME
$PreviousContract = $env:QUALITY_CONTRACT_DIR
$PreviousBackendImage = $env:QUALITY_BACKEND_IMAGE
$PreviousFrontendImage = $env:QUALITY_FRONTEND_IMAGE
$PreviousProxyImage = $env:QUALITY_PROXY_IMAGE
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
$RunTag = 'df-quality-' + [guid]::NewGuid().ToString('N')
$OwnedTags = [ordered]@{}
$FullExit = 1
$Clock = [Diagnostics.Stopwatch]::StartNew()
$ExecutionStages = [ordered]@{}
$ProductChecks = [ordered]@{}
foreach ($name in 'backend_quality', 'frontend_quality', 'media_resource', 'auth_gateway', 'litellm_integration',
    'institution_internal_network', 'institution_db_role', 'institution_browser') {
    $ProductChecks[$name] = @{ outcome = 'not_run'; exit = $null }
}
$inputKind = if ($SealedCandidate) { 'git_archive' } else { 'worktree' }
$Summary = [ordered]@{project = $QualityProject; candidate = $null; input_kind = $inputKind; image_ids = [ordered]@{};
    product_checks = $ProductChecks; environment_probes = [ordered]@{};
    execution_stages = $ExecutionStages; browser_groups = [ordered]@{}; institution_last_line = $null;
    end_head = $null; end_worktree_clean = $null}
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
    if ($ProductChecks.Contains($Name)) { $ProductChecks[$Name] = Get-QualityCheckResult $Code }
    else { $ExecutionStages[$Name] = $Code }
    if ($Code -ne 0) {
        $script:FullExit = if ($Code -eq 75) { 1 } else { $Code }
        throw "Full stage $Name failed (exit $Code)."
    }
}

function Save-FullBrowserGroup([string]$Kind, [Collections.IDictionary]$Group) {
    $Summary.environment_probes[$Kind] = $Group.environment_probes
    $Group.Remove('environment_probes')
    $Summary.browser_groups[$Kind] = $Group
    if ($Kind -eq 'institution') {
        $last = $Group.attempts[-1]
        $Summary.institution_last_line = $last.browser_last_line
        $checks = Get-QualityInstitutionProductChecks $Group
        foreach ($name in $checks.Keys) { $ProductChecks[$name] = $checks[$name] }
    } else {
        $ProductChecks.frontend_quality = Get-QualityBrowserProductCheck $Group
    }
    if ($Group.outcome -notin @('passed', 'inconclusive')) {
        $script:FullExit = $Group.exit
        throw "Full $Kind browser group $($Group.outcome) (exit $($Group.exit))."
    }
}

function Invoke-FullCompose([string]$Name, [string[]]$Arguments) {
    docker @Compose @Arguments
    $rc = $LASTEXITCODE
    Complete-FullStage $Name $rc
}

function New-FullImage([string]$Target) {
    $context = $SourceRoot
    $dockerfile = "$SourceRoot/$Target/Dockerfile.quality"
    $options = $BuildArgs
    if ($Target -eq 'proxy') {
        $context = Join-Path $SourceRoot 'infra/litellm'
        $dockerfile = "$context/Dockerfile"
        $options = @('--build-arg', "DRAMAFORGE_SOURCE_COMMIT=$Revision")
    }
    # Project names can be reused. Keep each image referenced until the last
    # browser attempt even if a concurrent build moves :local.
    $tag = "dramaforge-$Target-quality:$RunTag"
    $iidFile = Join-Path $QualityContractDir "$Target.iid"
    docker build -f $dockerfile -t "dramaforge-$Target-quality:local" -t $tag --iidfile $iidFile @options --label "org.opencontainers.image.revision=$Revision" $context
    $rc = $LASTEXITCODE
    Complete-FullStage "${Target}_build" $rc
    $ExecutionStages["${Target}_image_identity"] = 1
    $imageId = (Get-Content -LiteralPath $iidFile -Raw).Trim()
    if ($imageId -cnotmatch '^sha256:[0-9a-f]{64}$') { throw "The $Target build did not produce a valid image ID." }
    $OwnedTags[$tag] = $imageId
    $identity = [string](docker image inspect --format '{{.Id}}|{{index .Config.Labels "org.opencontainers.image.revision"}}' $imageId)
    $rc = $LASTEXITCODE
    if ($rc -ne 0 -or $identity -cne "$imageId|$Revision") {
        throw "The built $Target image ID or OCI revision does not match the Full input."
    }
    $ExecutionStages["${Target}_image_identity"] = 0
    $Summary.image_ids[$Target] = $imageId
}

function Close-FullResources {
    docker @Compose down --volumes --remove-orphans
    $rc = $LASTEXITCODE
    $ExecutionStages.cleanup = $rc
    $Summary.remaining_resources = Get-QualityProjectResourceCounts $QualityProject
    if (@($Summary.remaining_resources.Values | Where-Object { $_ -gt 0 }).Count) {
        throw 'Full left resources in its owned Compose project.'
    }
    if ($ExecutionStages.cleanup -ne 0) { throw "Quality resource cleanup failed (exit $($ExecutionStages.cleanup))." }
    $script:OwnResources = $false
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
    New-FullImage 'backend'
    $env:QUALITY_BACKEND_IMAGE = $Summary.image_ids.backend
    New-FullImage 'frontend'
    $env:QUALITY_FRONTEND_IMAGE = $Summary.image_ids.frontend

    # Start the stateful test dependencies independently. Waiting for their
    # health state avoids the Windows Compose wait/abort behavior that can keep
    # a completed dependency process attached after backend-quality exits.
    Assert-EmptyQualityProject $QualityProject
    $OwnResources = $true
    if ($env:GITHUB_OUTPUT) {
        # The CI fallback receives ownership only after the last preflight check.
        Add-Content -LiteralPath $env:GITHUB_OUTPUT -Value 'cleanup_owned=true' -Encoding utf8
    }
    Invoke-FullCompose 'stateful_start' @('up', '-d', '--no-build', '--pull', 'missing', 'postgres-quality', 'redis-quality', 'minio-quality')

    $ExecutionStages.stateful_ready = 1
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

    # Pull only missing external images, without including locally built dependencies.
    Invoke-FullCompose 'image_pull' @('pull', '--policy', 'missing', 'auth-gateway-quality', 'litellm-quality', 'litellm-db-quality')
    New-FullImage 'proxy'
    $env:QUALITY_PROXY_IMAGE = $Summary.image_ids.proxy

    # Backend publishes the OpenAPI contract into the shared contract directory.
    Invoke-FullCompose 'backend_quality' @('run', '--rm', '--no-deps', '--pull', 'never', 'backend-quality')

    # Real TLS and MinIO SDK streams; isolated synthetic 256MiB fixtures.
    Invoke-FullCompose 'media_resource' @('up', '--no-build', '--pull', 'never', '--abort-on-container-exit', '--exit-code-from', 'media-resource-quality', 'media-resource-quality')

    # Exercise the deployed Nginx config against a synthetic auth upstream.
    Invoke-FullCompose 'auth_gateway' @('up', '--no-build', '--pull', 'never', '--abort-on-container-exit', '--exit-code-from', 'auth-gateway-integration-quality', 'auth-gateway-integration-quality')

    # The integrity-pinned proxy uses only deterministic mock models here.
    Invoke-FullCompose 'litellm_integration' @('up', '--no-build', '--pull', 'never', '--abort-on-container-exit', '--exit-code-from', 'litellm-integration-quality', 'litellm-quality', 'litellm-integration-quality')

    # Frontend uses the exported contract and mock APIs. Release the services'
    # memory first, retaining ownership of their resources until normal cleanup.
    Invoke-FullCompose 'stateful_stop' @('stop')
    $front = Invoke-QualityBrowserGroup 'frontend' $QualityProject $SourceRoot $QualityContractDir $RepoRoot $Summary.head
    Save-FullBrowserGroup 'frontend' $front

    # The browser's real writes belong to a fresh institution project on every attempt.
    Close-FullResources
    $institution = Invoke-QualityBrowserGroup 'institution' $QualityProject $SourceRoot $QualityContractDir $RepoRoot $Summary.head
    Save-FullBrowserGroup 'institution' $institution
    if (@($Summary.browser_groups.Values | Where-Object { $_.outcome -eq 'inconclusive' }).Count) {
        $FullExit = 75
        Write-Warning 'Full is inconclusive. See environment_probes in summary.json.'
    } elseif (@($ProductChecks.Values | Where-Object { $_.outcome -ne 'passed' }).Count) {
        throw 'Full did not complete all product checks.'
    } else {
        $FullExit = 0
    }
} catch {
    $Summary.error = $_.Exception.Message
    Write-Error $Summary.error -ErrorAction Continue
}
finally {
    try {
        # A failed explicit close must retain its first exit and sealed inputs.
        if ($OwnResources -and -not $ExecutionStages.Contains('cleanup')) {
            Close-FullResources
        }
    } catch {
        if ($FullExit -in @(0, 75)) { $FullExit = 1 }
        $Summary.cleanup_error = $_.Exception.Message
        Write-Error $Summary.cleanup_error -ErrorAction Continue
    } finally {
        # A missing or reassigned tag is no longer ours to remove. Tag cleanup
        # is best effort and must preserve the stage exit and caller environment.
        foreach ($tag in $OwnedTags.Keys) {
            try {
                $currentId = [string](docker image inspect --format '{{.Id}}' $tag 2>$null)
                $rc = $LASTEXITCODE
                if ($rc -ne 0 -or $currentId -cne $OwnedTags[$tag]) {
                    Write-Warning "Retaining unverified quality tag $tag."
                    continue
                }
                docker image rm $tag 2>$null | Out-Null
                $rc = $LASTEXITCODE
                if ($rc -ne 0) { Write-Warning "Could not remove quality tag $tag (exit $rc)." }
            } catch { Write-Warning "Could not clean up quality tag $tag." }
        }
        $env:COMPOSE_PROJECT_NAME = $PreviousProject
        $env:QUALITY_CONTRACT_DIR = $PreviousContract
        $env:QUALITY_BACKEND_IMAGE = $PreviousBackendImage
        $env:QUALITY_FRONTEND_IMAGE = $PreviousFrontendImage
        $env:QUALITY_PROXY_IMAGE = $PreviousProxyImage
        Pop-Location
    }
    if ($OutputOwner) {
        try { Assert-QualityCallerUnchanged $RepoRoot $Summary }
        catch {
            if ($FullExit -in @(0, 75)) { $FullExit = 1 }
            $Summary.caller_state_error = $_.Exception.Message
            Write-Error $Summary.caller_state_error -ErrorAction Continue
        }
        try {
            if ($SealedCandidate) {
                if (-not (Test-QualityOutputBoundary $RepoRoot $QualityContractDir)) { throw 'Candidate output boundary changed.' }
                Get-QualityOutputEntries $QualityContractDir | Out-Null
                Assert-QualityOutputOwner $QualityContractDir $OutputOwner
                if (-not $OwnResources -and $Summary.browser_groups.institution.outcome -ne 'cleanup_failed') {
                    foreach ($name in 'candidate-source', 'candidate-source.tar', 'isolated.env') {
                        $path = Join-Path $QualityContractDir $name
                        if (Test-Path -LiteralPath $path) { Remove-Item -LiteralPath $path -Recurse -Force }
                    }
                }
            }
            if ($FullExit -eq 0 -and -not $KeepArtifacts) {
                $keep = @('summary.json')
                if (@($Summary.browser_groups.Values.attempts | Where-Object { $_.outcome -eq 'inconclusive' }).Count) {
                    $keep += 'playwright-results'
                }
                Clear-QualityOutput $RepoRoot $QualityContractDir $OutputOwner $keep
            }
        } catch {
            if ($FullExit -in @(0, 75)) { $FullExit = 1 }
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
            $Summary.outcome = switch ($FullExit) {
                0 { 'passed' }
                75 { 'inconclusive' }
                default { 'failed' }
            }
            $Summary.exit = $FullExit
            $Summary | ConvertTo-Json -Depth 10 | Set-Content -LiteralPath $summaryPath -Encoding utf8
        } catch {
            if ($FullExit -in @(0, 75)) { $FullExit = 1 }
            Write-Error $_.Exception.Message -ErrorAction Continue
        }
    }
}
exit $FullExit
