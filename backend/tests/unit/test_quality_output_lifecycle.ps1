param([string]$Scenario, [string]$ScenarioRoot)

$ErrorActionPreference = 'Stop'

if ($Scenario) {
    # Child process: execute the real entrypoint with synthetic Docker responses.
    $env:GITHUB_OUTPUT = $null
    $env:COMPOSE_PROJECT_NAME = 'df-quality-lifecycle-test'
    $env:QUALITY_BACKEND_IMAGE = 'prior-backend'
    $env:QUALITY_FRONTEND_IMAGE = 'prior-frontend'
    $env:QUALITY_CONTRACT_DIR = Join-Path $ScenarioRoot 'tmp/output'
    $global:QualityLifecycleOutputPath = $env:QUALITY_CONTRACT_DIR
    $global:QualityLifecycleCallsPath = Join-Path $ScenarioRoot 'calls.txt'
    $global:QualityLifecycleOutsidePath = Join-Path $ScenarioRoot 'outside'
    New-Item -ItemType Directory -Path $global:QualityLifecycleOutsidePath | Out-Null
    Set-Content -LiteralPath (Join-Path $global:QualityLifecycleOutsidePath 'sentinel') -Value 'keep'
    if ($Scenario -eq 'external') {
        $env:QUALITY_CONTRACT_DIR = Join-Path $global:QualityLifecycleOutsidePath 'output'
        $global:QualityLifecycleOutputPath = $env:QUALITY_CONTRACT_DIR
    }
    if ($Scenario -eq 'parent-link') {
        $linkType = if ([IO.Path]::DirectorySeparatorChar -eq '\') { 'Junction' } else { 'SymbolicLink' }
        New-Item -ItemType $linkType -Path (Join-Path $ScenarioRoot 'tmp') -Target $global:QualityLifecycleOutsidePath | Out-Null
    }
    if ($Scenario -eq 'nonempty') {
        New-Item -ItemType Directory -Path $global:QualityLifecycleOutputPath -Force | Out-Null
        Set-Content -LiteralPath (Join-Path $global:QualityLifecycleOutputPath 'sentinel') -Value 'keep'
    }
    $global:QualityLifecycleScenario = $Scenario
    $realGit = $Scenario.StartsWith('candidate-') -or $Scenario -in @('full-dirty', 'smoke-dirty')
    if ($realGit) {
        # Use real Git archives with caller content that differs from the tested commit.
        git -C $ScenarioRoot init --quiet
        Set-Content -LiteralPath (Join-Path $ScenarioRoot '.gitignore') -Value @('/tmp/', '/calls.txt', '/github-output.txt')
        Set-Content -LiteralPath (Join-Path $ScenarioRoot 'docker-compose.quality.yml') -Value 'name: sealed-fixture'
        Set-Content -LiteralPath (Join-Path $ScenarioRoot 'input.txt') -Value 'candidate bytes'
        if ($Scenario -eq 'smoke-dirty') {
            New-Item -ItemType Directory -Path (Join-Path $ScenarioRoot 'frontend/tests/institution') -Force | Out-Null
            Set-Content -LiteralPath (Join-Path $ScenarioRoot 'frontend/tests/institution/journey.spec.ts') -Value '// fixture'
        }
        git -C $ScenarioRoot add .
        git -C $ScenarioRoot -c user.name=Fixture -c user.email=fixture@example.invalid -c core.hooksPath=/dev/null commit --quiet -m candidate
        if ($LASTEXITCODE -ne 0) { throw 'Cannot initialize candidate fixture.' }
        $global:QualityLifecycleCandidate = [string](git -C $ScenarioRoot rev-parse HEAD)
        Set-Content -LiteralPath (Join-Path $ScenarioRoot 'input.txt') -Value 'caller commit bytes'
        Set-Content -LiteralPath (Join-Path $ScenarioRoot '.env') -Value '# caller only'
        git -C $ScenarioRoot add -f input.txt .env
        git -C $ScenarioRoot -c user.name=Fixture -c user.email=fixture@example.invalid -c core.hooksPath=/dev/null commit --quiet -m caller
        if ($LASTEXITCODE -ne 0) { throw 'Cannot initialize caller fixture.' }
        $global:QualityLifecycleCallerHead = [string](git -C $ScenarioRoot rev-parse HEAD)
        if (@(git -C $ScenarioRoot status --porcelain).Count) { throw 'Git fixture should begin clean.' }
        if ($Scenario -in @('candidate-dirty', 'full-dirty', 'smoke-dirty')) {
            Set-Content -LiteralPath (Join-Path $ScenarioRoot 'operator-probe.txt') -Value 'untracked fixture'
        }
        $global:QualityLifecycleDown = $false
        $env:GITHUB_OUTPUT = Join-Path $ScenarioRoot 'github-output.txt'
    } elseif (-not $Scenario.StartsWith('smoke-')) {
        $env:GITHUB_OUTPUT = Join-Path $ScenarioRoot 'github-output.txt'
        function git {
            $global:LASTEXITCODE = 0
            if ($args[-1] -eq 'HEAD') { 'f' * 40 }
        }
    }
    if ($Scenario.StartsWith('smoke-')) {
        $env:QUALITY_BACKEND_IMAGE = 'sha256:' + ('a' * 64)
        $env:QUALITY_FRONTEND_IMAGE = 'sha256:' + ('b' * 64)
        $spec = 'frontend/tests/institution/journey.spec.ts'
        New-Item -ItemType Directory -Path (Join-Path $ScenarioRoot 'frontend/tests/institution') -Force | Out-Null
        Set-Content -LiteralPath (Join-Path $ScenarioRoot $spec) -Value '// fixture'
        if ($Scenario -eq 'smoke-spec-escape') {
            $spec = 'frontend/tests/institution/../../../outside.spec.ts'
            Set-Content -LiteralPath (Join-Path $ScenarioRoot 'outside.spec.ts') -Value '// another fixture'
        }
        if ($Scenario -eq 'smoke-parent-link') {
            $linkType = if ([IO.Path]::DirectorySeparatorChar -eq '\') { 'Junction' } else { 'SymbolicLink' }
            New-Item -ItemType $linkType -Path (Join-Path $ScenarioRoot 'tmp') -Target $global:QualityLifecycleOutsidePath | Out-Null
        }
        if (-not $realGit) {
            function git {
                $global:LASTEXITCODE = 0
                if ($args[-1] -eq 'HEAD') { 'c' * 40 }
                elseif ($args[-1] -match ':frontend/tests/institution/journey\.spec\.ts$') { 'd' * 40 }
            }
        }
    }
    function docker {
        $command = $args -join ' '
        Add-Content -LiteralPath $global:QualityLifecycleCallsPath -Value $command
        $global:LASTEXITCODE = 0
        if ($global:QualityLifecycleScenario.StartsWith('candidate-')) {
            if ($command -match '^(container|network|volume) ls .*label=com\.docker\.compose\.project=df-quality-lifecycle-test') {
                if (($global:QualityLifecycleScenario -eq 'candidate-existing-scope' -and $args[0] -eq 'volume') -or
                    ($global:QualityLifecycleScenario -eq 'candidate-cleanup-remnant' -and $global:QualityLifecycleDown -and $args[0] -eq 'container')) {
                    'earlier-resource'
                }
                return
            }
            if ($args[0] -eq 'build') {
                $root = Join-Path $global:QualityLifecycleOutputPath 'candidate-source'
                if ($args[-1] -cne $root -or "org.opencontainers.image.revision=$global:QualityLifecycleCandidate" -notin $args -or
                    (Get-Content -LiteralPath (Join-Path $root 'input.txt')) -cne 'candidate bytes' -or
                    (Test-Path -LiteralPath (Join-Path $root '.env'))) { throw 'Candidate build consumed caller content.' }
                $iidIndex = [Array]::IndexOf($args, '--iidfile')
                $digit = if ($command -match 'backend/Dockerfile') { 'a' } else { 'b' }
                Set-Content -LiteralPath $args[$iidIndex + 1] -Value ('sha256:' + ($digit * 64)) -NoNewline
                return
            }
            if ($command.StartsWith('image inspect ')) {
                $revision = if ($global:QualityLifecycleScenario -eq 'candidate-bad-revision') { 'e' * 40 }
                    else { $global:QualityLifecycleCandidate }
                "$($args[-1])|$revision"
                return
            }
            if ($args[0] -eq 'inspect') { 'healthy'; return }
            if ($command -match '^network inspect .* df-quality-lifecycle-test_institution-quality$') {
                $internal = if ($global:QualityLifecycleScenario -eq 'candidate-noninternal') { 'false' } else { 'true' }
                "$internal|df-quality-lifecycle-test"
                return
            }
            if ($command -notmatch '^compose --env-file .*isolated\.env --project-directory .*candidate-source -p df-quality-lifecycle-test -f .*candidate-source[\\/]docker-compose\.quality\.yml ') {
                throw 'Candidate Compose read caller resources or .env.'
            }
            if ($env:QUALITY_BACKEND_IMAGE -cne ('sha256:' + ('a' * 64)) -or
                $env:QUALITY_FRONTEND_IMAGE -cne ('sha256:' + ('b' * 64))) { throw 'Candidate used unpinned images.' }
            if ($command -match ' ps -q ') { 'synthetic-container'; return }
            if ($command -match ' exec -T institution-api-quality ') {
                if ($command -notmatch 'dramaforge_director_checkpoint' -or $command -notmatch 'rolbypassrls') {
                    throw 'Candidate omitted the application and checkpoint role checks.'
                }
                if ($global:QualityLifecycleScenario -eq 'candidate-db-failed') { $global:LASTEXITCODE = 37 }
                else { '{"role":"fixture"}' }
                return
            }
            if ($command -match ' run --rm --no-deps institution-browser-quality$') {
                if ($global:QualityLifecycleScenario -eq 'candidate-drift-dirty') {
                    Set-Content -LiteralPath (Join-Path $ScenarioRoot 'operator-probe.txt') -Value 'appeared during the run'
                }
                if ($global:QualityLifecycleScenario -eq 'candidate-drift-head') {
                    git -C $ScenarioRoot -c user.name=Fixture -c user.email=fixture@example.invalid -c core.hooksPath=/dev/null commit --allow-empty --quiet -m drift
                    if ($LASTEXITCODE -ne 0) { throw 'Cannot move caller HEAD during the fixture.' }
                }
                '  11 passed (100s)'
            }
            if ($command -match ' down --volumes --remove-orphans$') { $global:QualityLifecycleDown = $true }
            return
        }
        if ($global:QualityLifecycleScenario.StartsWith('smoke-')) {
            if ($command.StartsWith('image inspect ')) { "$($args[-1])|$('c' * 40)"; return }
            if ($command -match '^(container|network|volume) ls .*label=com\.docker\.compose\.project=df-quality-cccccccc-spec-[a-f0-9]{12}') {
                if ($global:QualityLifecycleScenario -eq 'smoke-resources-owned') { 'earlier-container' }
                return
            }
            if ($command -match '^network inspect .* (df-quality-cccccccc-spec-[a-f0-9]{12})_institution-quality$') {
                $internal = if ($global:QualityLifecycleScenario -eq 'smoke-noninternal') { 'false' } else { 'true' }
                "$internal|$($Matches[1])"
                return
            }
            if ($command -notmatch '^compose --env-file .*isolated\.env .* -p df-quality-cccccccc-spec-[a-f0-9]{12} ') {
                throw 'Smoke attempted to use an inherited or external resource scope.'
            }
            if ($command -match ' up ' -and $command -notmatch 'up .*--no-build .*--pull never') {
                throw 'Smoke attempted to build or pull images.'
            }
            if ($command -match ' run .*institution-browser-quality ') {
                if ($args[-3] -cne '/workspace/frontend/tests/institution/journey.spec.ts' -or
                    $args[-2] -cne ('d' * 40) -or
                    $args[-1] -cne '^/workspace/frontend/tests/institution/journey\.spec\.ts$') {
                    throw 'Smoke failed to anchor the spec selection and image blob.'
                }
                $testOutput = Join-Path $env:QUALITY_CONTRACT_DIR 'playwright-results/institution/journey'
                New-Item -ItemType Directory -Path $testOutput -Force | Out-Null
                foreach ($name in 'test-failed-1.png', 'trace.zip', 'episode-1.mp4', 'episode-1.srt', 'poster.png', 'error-context.md') {
                    Set-Content -LiteralPath (Join-Path $testOutput $name) -Value 'fixture'
                }
                if ($global:QualityLifecycleScenario -eq 'smoke-browser-failed') {
                    $global:LASTEXITCODE = 29
                    '  1 failed'
                } else { '  3 passed (41s)' }
            }
            return
        }
        if ($command.StartsWith('image inspect ')) { "$($args[-1])|$('f' * 40)"; return }
        if ($command -match '^network inspect .* df-quality-lifecycle-test_institution-quality$') {
            if ($global:QualityLifecycleScenario -eq 'institution-network-failed') { 'false|df-quality-lifecycle-test' }
            else { 'true|df-quality-lifecycle-test' }
            return
        }
        if ($command -match ' exec -T institution-api-quality ') {
            if ($global:QualityLifecycleScenario -eq 'institution-role-failed') { $global:LASTEXITCODE = 37 }
            else { '{"role":"fixture"}' }
            return
        }
        if ($args[0] -eq 'inspect') { 'healthy'; return }
        if ($command -match ' ps -q ') { 'synthetic-container'; return }
        if ($args[0] -eq 'build') {
            $iidIndex = [Array]::IndexOf($args, '--iidfile')
            if ($iidIndex -lt 0) { throw 'A build must return its own immutable image ID.' }
            if ("org.opencontainers.image.revision=$('f' * 40)" -notin $args) { throw 'Default Full did not bind caller HEAD.' }
            $digit = if ($command -match 'backend/Dockerfile') { 'a' } else { 'b' }
            $identity = if ($global:QualityLifecycleScenario -eq 'invalid-id') { 'not-an-image' } else { 'sha256:' + ($digit * 64) }
            Set-Content -LiteralPath $args[$iidIndex + 1] -Value $identity -NoNewline
            Set-Content -LiteralPath (Join-Path $global:QualityLifecycleOutputPath 'openapi.json') -Value '{}'
            if ($global:QualityLifecycleScenario -eq 'owner-changed') {
                Set-Content -LiteralPath (Join-Path $global:QualityLifecycleOutputPath '.quality-owner') -Value 'other-run'
            }
            if ($global:QualityLifecycleScenario -eq 'child-link' -and
                -not (Test-Path -LiteralPath (Join-Path $global:QualityLifecycleOutputPath 'linked'))) {
                $linkType = if ([IO.Path]::DirectorySeparatorChar -eq '\') { 'Junction' } else { 'SymbolicLink' }
                New-Item -ItemType $linkType -Path (Join-Path $global:QualityLifecycleOutputPath 'linked') -Target $global:QualityLifecycleOutsidePath | Out-Null
            }
            if ($global:QualityLifecycleScenario -eq 'failed') { $global:LASTEXITCODE = 17 }
        }
        # Mutable tags could now refer to another build; every stage must use our IDs.
        if ($args[0] -eq 'compose' -and $command -match ' (up|run) ') {
            if ($env:QUALITY_BACKEND_IMAGE -cne ('sha256:' + ('a' * 64)) -or
                $env:QUALITY_FRONTEND_IMAGE -cne ('sha256:' + ('b' * 64))) {
                throw 'A runtime stage resolved shared mutable tags instead of build IDs.'
            }
        }
        if ($command -match ' down ' -and $global:QualityLifecycleScenario -eq 'cleanup-failed') {
            $global:LASTEXITCODE = 19
        }
        if ($global:QualityLifecycleScenario -eq 'institution-start-failed' -and
            $command -match ' up .*--wait .*institution-api-quality') {
            $global:LASTEXITCODE = 23
        }
        if ($global:QualityLifecycleScenario -eq 'institution-browser-failed' -and
            $command -match ' run .*institution-browser-quality') {
            $global:LASTEXITCODE = 29
        }
        if ($command -match ' run --rm --no-deps institution-browser-quality$' -and $global:LASTEXITCODE -eq 0) {
            '  11 passed (100s)'
        }
    }
    if ($Scenario.StartsWith('candidate-')) {
        $candidate = if ($Scenario -eq 'candidate-missing') { 'c' * 40 } else { $global:QualityLifecycleCandidate }
        & (Join-Path $ScenarioRoot 'scripts/run_quality_in_docker.ps1') -Stage Full -Candidate $candidate
        if ($env:QUALITY_BACKEND_IMAGE -ne 'prior-backend' -or $env:QUALITY_FRONTEND_IMAGE -ne 'prior-frontend') {
            throw 'Candidate did not restore caller image configuration.'
        }
        exit $LASTEXITCODE
    }
    if ($Scenario.StartsWith('smoke-')) {
        & (Join-Path $ScenarioRoot 'scripts/run_institution_checks.ps1') -Spec $spec
        exit $LASTEXITCODE
    }
    if ($Scenario.StartsWith('offline-')) {
        . (Join-Path $ScenarioRoot 'scripts/quality_output.ps1')
        $repo = $ScenarioRoot
        $work = $global:QualityLifecycleOutputPath
        $bundle = Join-Path $work 'bundle'
        $outputOwner = New-QualityOutput $work
        New-Item -ItemType Directory -Path $bundle | Out-Null
        Set-Content -LiteralPath (Join-Path $bundle 'synthetic-archive') -Value 'fixture'
        $PreviousProject = $env:COMPOSE_PROJECT_NAME
        $project = 'dramaforge-install-synthetic'
        $OwnStack = $true
        $OwnProbe = $false
        $Verified = $Scenario -ne 'offline-failed'
        $KeepArtifacts = $Scenario -eq 'offline-keep'
        $tokens = $null
        $parseErrors = $null
        $tree = [Management.Automation.Language.Parser]::ParseFile(
            (Join-Path $ScenarioRoot 'scripts/verify_offline_install.ps1'), [ref]$tokens, [ref]$parseErrors)
        if ($parseErrors.Count) { throw ($parseErrors | Out-String) }
        $cleanup = @($tree.EndBlock.Statements | Where-Object { $_ -is [Management.Automation.Language.TryStatementAst] })[0].Finally
        # Exercise the installer's actual cleanup block without building multi-GB packages.
        $cleanupText = $cleanup.Extent.Text
        . ([scriptblock]::Create($cleanupText.Substring(1, $cleanupText.Length - 2)))
        exit $LASTEXITCODE
    }
    $runner = Join-Path $ScenarioRoot 'scripts/run_quality_in_docker.ps1'
    if ($Scenario -eq 'keep') { & $runner -Stage Full -KeepArtifacts }
    else { & $runner -Stage Full }
    if ($env:QUALITY_BACKEND_IMAGE -ne 'prior-backend' -or $env:QUALITY_FRONTEND_IMAGE -ne 'prior-frontend') {
        throw 'Caller image configuration was not restored.'
    }
    exit $LASTEXITCODE
}

$repoRoot = [IO.Path]::GetFullPath((Join-Path $PSScriptRoot '../../..'))
$testRoot = Join-Path ([IO.Path]::GetTempPath()) ('df-quality-lifecycle-' + [guid]::NewGuid().ToString('N'))
$shellName = if ([IO.Path]::DirectorySeparatorChar -eq '\') { 'pwsh.exe' } else { 'pwsh' }
$shellPath = Join-Path $PSHOME $shellName
if (-not (Test-Path -LiteralPath $shellPath) -and [IO.Path]::DirectorySeparatorChar -eq '\') {
    # Windows PowerShell host without pwsh: the entrypoint is host-shell agnostic.
    $shellPath = Join-Path $PSHOME 'powershell.exe'
}
if (-not (Test-Path -LiteralPath $shellPath)) {
    throw "No PowerShell host found for the lifecycle test: $shellPath"
}
$scenarios = @('success', 'keep', 'failed', 'cleanup-failed', 'nonempty', 'external', 'parent-link', 'child-link', 'owner-changed', 'invalid-id', 'institution-start-failed', 'institution-browser-failed', 'offline-success', 'offline-failed', 'offline-keep')
$scenarios += @('institution-network-failed', 'institution-role-failed')
$scenarios += @('smoke-success', 'smoke-browser-failed', 'smoke-resources-owned', 'smoke-spec-escape', 'smoke-parent-link', 'smoke-noninternal')
$scenarios += @('candidate-success', 'candidate-missing', 'candidate-existing-scope', 'candidate-bad-revision',
    'candidate-noninternal', 'candidate-db-failed', 'candidate-cleanup-remnant')
$scenarios += @('full-dirty', 'candidate-dirty', 'smoke-dirty', 'candidate-drift-head', 'candidate-drift-dirty')
try {
    # Exercise source preflight against real Git state, without Docker or bundles.
    $sourceRoot = Join-Path $testRoot 'offline-source'
    New-Item -ItemType Directory -Path (Join-Path $sourceRoot 'scripts') -Force | Out-Null
    foreach ($file in @('verify_offline_install.ps1', 'quality_output.ps1')) {
        Copy-Item -LiteralPath (Join-Path $repoRoot "scripts/$file") -Destination (Join-Path $sourceRoot 'scripts')
    }
    Set-Content -LiteralPath (Join-Path $sourceRoot 'scripts/release_contract.py') -Value '# committed manifest generator'
    Set-Content -LiteralPath (Join-Path $sourceRoot 'scripts/maintenance_cold_backup.py') -Value '# committed bundled maintenance'
    Set-Content -LiteralPath (Join-Path $sourceRoot 'README.md') -Value 'documentation'
    # Keep the fixture repository byte-stable on Windows hosts whose global
    # autocrlf setting would otherwise emit line-ending warnings during git.
    $env:GIT_CONFIG_COUNT = '1'
    $env:GIT_CONFIG_KEY_0 = 'core.autocrlf'
    $env:GIT_CONFIG_VALUE_0 = 'false'
    git -C $sourceRoot init --quiet 2>$null
    git -C $sourceRoot add . 2>$null
    git -C $sourceRoot -c user.name=Fixture -c user.email=fixture@example.invalid -c core.hooksPath=/dev/null commit --quiet -m fixture 2>$null
    if ($LASTEXITCODE -ne 0) { throw 'Cannot initialize source preflight fixture.' }
    function docker { throw 'source-preflight-passed' }
    Add-Content -LiteralPath (Join-Path $sourceRoot 'README.md') -Value 'uncommitted documentation'
    $sourceCases = [ordered]@{
        'README.md' = 'source-preflight-passed'
        'scripts/release_contract.py' = 'Commit runtime/build inputs'
        'scripts/maintenance_cold_backup.py' = 'Commit runtime/build inputs'
        'scripts/p0_backup_restore.py' = 'Commit untracked build inputs'
    }
    foreach ($relative in $sourceCases.Keys) {
        $inputPath = Join-Path $sourceRoot $relative
        $original = if (Test-Path -LiteralPath $inputPath) { [IO.File]::ReadAllBytes($inputPath) }
        $wasPresent = Test-Path -LiteralPath $inputPath
        Add-Content -LiteralPath $inputPath -Value '# changed input'
        $failure = $null
        try { & (Join-Path $sourceRoot 'scripts/verify_offline_install.ps1') }
        catch { $failure = $_.Exception.Message }
        if ($wasPresent) { [IO.File]::WriteAllBytes($inputPath, $original) }
        else { Remove-Item -LiteralPath $inputPath }
        $expected = $sourceCases[$relative]
        if (-not $failure -or -not $failure.StartsWith($expected)) { throw "Unexpected source preflight: $failure" }
        if (Test-Path -LiteralPath (Join-Path $sourceRoot 'tmp')) { throw 'Preflight created output before validation.' }
    }
    Write-Output 'PASS offline-source-preflight'

    # Run the installer's real preconfigured and same-image branches with a synthetic engine.
    $installRoot = Join-Path $testRoot 'installer-update'
    New-Item -ItemType Directory -Path $installRoot | Out-Null
    Copy-Item -LiteralPath (Join-Path $repoRoot 'install.ps1') -Destination $installRoot
    $sourceId = 'a' * 40
    $global:InstallerBackendId = 'sha256:' + ('b' * 64)
    $global:InstallerFrontendId = 'sha256:' + ('f' * 64)
    $global:InstallerSourceId = $sourceId
    $global:InstallerCalls = [Collections.Generic.List[string]]::new()
    $global:InstallerFailure = ''
    Set-Content -LiteralPath (Join-Path $installRoot 'release.env') -Value @(
        'DRAMAFORGE_VERSION=fixture', "DRAMAFORGE_SOURCE_COMMIT=$sourceId",
        'DRAMAFORGE_BACKEND_IMAGE=backend:fixture', 'DRAMAFORGE_FRONTEND_IMAGE=frontend:fixture',
        "DRAMAFORGE_BACKEND_IMAGE_ID=$global:InstallerBackendId", "DRAMAFORGE_FRONTEND_IMAGE_ID=$global:InstallerFrontendId")
    New-Item -ItemType Directory -Path (Join-Path $installRoot 'scripts'), (Join-Path $installRoot 'infra/litellm') -Force | Out-Null
    Set-Content -LiteralPath (Join-Path $installRoot 'docker-compose.yml') -Value 'name: fixture'
    foreach ($member in @('release-manifest.json', '.env.example', 'docker-compose.offline.yml', 'images.tar.gz',
        'scripts/release_contract.py', 'scripts/maintenance_cold_backup.py', 'scripts/upgrade_release.py', 'scripts/p0_backup_restore.py', 'scripts/evidence_context.py',
        'infra/litellm/config.yaml', 'infra/litellm/proxy_policy.py', 'infra/litellm/transport_policy.py', 'infra/litellm/bootstrap_keys.py')) {
        Set-Content -LiteralPath (Join-Path $installRoot $member) -Value 'fixture'
    }
    $checksums = Get-ChildItem -LiteralPath $installRoot -Recurse -File -Force | ForEach-Object {
        $relative = $_.FullName.Substring($installRoot.Length + 1).Replace('\','/')
        (Get-FileHash -LiteralPath $_.FullName).Hash.ToLowerInvariant() + "  ./$relative"
    }
    [IO.File]::WriteAllLines((Join-Path $installRoot 'BUNDLE_SHA256SUMS'), $checksums)
    $envPath = Join-Path $installRoot '.env'
    Set-Content -LiteralPath $envPath -Value @('SESSION_SECRET=synthetic-secret', 'DRAMAFORGE_VERSION=old')
    function docker {
        $command = $args -join ' '
        $global:InstallerCalls.Add($command)
        $global:LASTEXITCODE = 0
        if ($command -eq 'compose version' -or $args[0] -in @('ps','volume','load')) { return }
        if ($command.StartsWith('image inspect ')) {
            if ($global:InstallerFailure -eq 'missing-image') { $global:LASTEXITCODE = 8; return }
            $backend = $args[-1] -in @('backend:fixture', $global:InstallerBackendId)
            $id = if ($backend) { $global:InstallerBackendId } else { $global:InstallerFrontendId }
            if ($global:InstallerFailure -eq 'wrong-image') { $id = 'sha256:' + ('e' * 64) }
            "$id $global:InstallerSourceId fixture"
            return
        }
        if ($args[0] -eq 'run' -and 'check-bundle' -in $args) {
            if ($global:InstallerBackendId -notin $args -or '--offline' -notin $args) {
                throw 'Installer checked the bundle using the wrong image or mode.'
            }
            if ($global:InstallerFailure -eq 'wrong-manifest') { $global:LASTEXITCODE = 10 }
            return
        }
        if ($command -match ' --profile maintenance config --format json$') { '{}'; return }
        if ($args[0] -eq 'run' -and '--check-compose' -in $args) {
            if ($args[7] -cne $global:InstallerBackendId -or $args[-1] -cne $global:InstallerFrontendId) {
                throw 'Installer checked Compose using the wrong images.'
            }
            if ($global:InstallerFailure -eq 'wrong-config') { $global:LASTEXITCODE = 9 }
            return
        }
        if ($command -match ' up -d --no-build --pull never$') {
            if ($env:DRAMAFORGE_BACKEND_IMAGE -cne $global:InstallerBackendId -or
                $env:DRAMAFORGE_FRONTEND_IMAGE -cne $global:InstallerFrontendId) {
                throw 'Installer attempted startup with unverified image values.'
            }
        }
        throw 'installer-before-services'
    }
    Push-Location
    try {
        $cases = [ordered]@{ initial = 'installer-before-services'; restart = 'installer-before-services';
            'missing-image' = 'Application image identity'; 'wrong-image' = 'Application image ID';
            'wrong-manifest' = 'The release manifest and release.env disagree'; 'wrong-config' = 'The release Compose configuration' }
        foreach ($name in $cases.Keys) {
            $global:InstallerCalls.Clear()
            $global:InstallerFailure = $name
            $failure = $null
            try { & (Join-Path $installRoot 'install.ps1') -Offline }
            catch { $failure = $_.Exception.Message }
            if (!$failure -or !$failure.StartsWith($cases[$name])) { throw "Unexpected installer result ($name): $failure" }
            $started = @($global:InstallerCalls | Where-Object { $_ -match ' up ' }).Count
            $loaded = @($global:InstallerCalls | Where-Object { $_ -match '^load ' }).Count
            if ($started -ne [int]($name -in @('initial','restart')) -or $loaded -ne [int]($name -eq 'initial')) {
                throw "Installer unexpectedly started or reloaded the archive ($name)."
            }
        }
    } finally { Pop-Location }
    $updated = Get-Content -LiteralPath $envPath
    foreach ($line in @('SESSION_SECRET=synthetic-secret', 'DRAMAFORGE_VERSION=fixture', "DRAMAFORGE_SOURCE_COMMIT=$sourceId",
        "DRAMAFORGE_BACKEND_IMAGE=$global:InstallerBackendId", "DRAMAFORGE_FRONTEND_IMAGE=$global:InstallerFrontendId")) {
        if ($line -notin $updated) { throw 'Installer lost settings or release identity.' }
    }
    if (@(Get-ChildItem -LiteralPath $installRoot -Filter '.env.updating.*' -Force).Count) { throw 'Installer retained temporary secrets.' }
    Write-Output 'PASS installer-update'

    # Run the actual save/compress block with a small synthetic Docker stream.
    $tokens = $null
    $parseErrors = $null
    $tree = [Management.Automation.Language.Parser]::ParseFile(
        (Join-Path $repoRoot 'scripts/verify_offline_install.ps1'), [ref]$tokens, [ref]$parseErrors)
    if ($parseErrors.Count) { throw ($parseErrors | Out-String) }
    $archiveBlock = $tree.Find({ param($node)
        $node -is [Management.Automation.Language.TryStatementAst] -and
        $node.Body.Statements[0].Extent.Text.StartsWith('docker save ')
    }, $true)
    if (-not $archiveBlock) { throw 'Missing archive lifecycle block.' }
    foreach ($saveFails in @($false, $true)) {
        $work = Join-Path $testRoot "archive-$saveFails"
        $bundle = Join-Path $work 'bundle'
        New-Item -ItemType Directory -Path $bundle -Force | Out-Null
        $tarPath = Join-Path $work 'images.tar'
        $runtimeImages = @('synthetic:image')
        function docker {
            [IO.File]::WriteAllBytes($args[2], [byte[]](1, 2, 3, 4))
            $global:LASTEXITCODE = if ($saveFails) { 1 } else { 0 }
        }
        $failed = $false
        try { . ([scriptblock]::Create($archiveBlock.Extent.Text)) }
        catch { if (-not $saveFails) { throw }; $failed = $true }
        if ($failed -ne $saveFails -or (Test-Path -LiteralPath $tarPath)) {
            throw 'Archive failure propagation or raw intermediate cleanup failed.'
        }
        if (-not $saveFails) {
            $stream = [IO.File]::OpenRead((Join-Path $bundle 'images.tar.gz'))
            $gzip = [IO.Compression.GZipStream]::new($stream, [IO.Compression.CompressionMode]::Decompress)
            try {
                foreach ($expected in 1, 2, 3, 4, -1) {
                    if ($gzip.ReadByte() -ne $expected) { throw 'Compressed stream content changed.' }
                }
            } finally { $gzip.Dispose(); $stream.Dispose() }
        }
    }
    Write-Output 'PASS offline-archive-lifecycle'

    foreach ($name in $scenarios) {
        $caseRoot = Join-Path $testRoot $name
        New-Item -ItemType Directory -Path (Join-Path $caseRoot 'scripts') -Force | Out-Null
        Copy-Item -LiteralPath (Join-Path $repoRoot 'scripts/run_quality_in_docker.ps1') -Destination (Join-Path $caseRoot 'scripts')
        Copy-Item -LiteralPath (Join-Path $repoRoot 'scripts/run_institution_checks.ps1') -Destination (Join-Path $caseRoot 'scripts')
        Copy-Item -LiteralPath (Join-Path $repoRoot 'scripts/quality_output.ps1') -Destination (Join-Path $caseRoot 'scripts')
        Copy-Item -LiteralPath (Join-Path $repoRoot 'scripts/verify_offline_install.ps1') -Destination (Join-Path $caseRoot 'scripts')
        $previousPreference = $ErrorActionPreference
        $ErrorActionPreference = 'Continue'
        try {
            $result = & $shellPath -NoProfile -File $PSCommandPath -Scenario $name -ScenarioRoot $caseRoot 2>&1
            $resultCode = $LASTEXITCODE
        } finally {
            $ErrorActionPreference = $previousPreference
        }
        if ($name -in @('full-dirty', 'candidate-dirty', 'smoke-dirty')) {
            if ($resultCode -ne 1 -or ($result | Out-String) -notmatch 'requires a clean worktree' -or
                (Test-Path -LiteralPath (Join-Path $caseRoot 'tmp')) -or
                (Test-Path -LiteralPath (Join-Path $caseRoot 'calls.txt')) -or
                (Test-Path -LiteralPath (Join-Path $caseRoot 'github-output.txt'))) {
                throw "${name}: dirty Git preflight had side effects or the wrong exit. $result"
            }
            Write-Output "PASS $name"
            continue
        }
        if ($name.StartsWith('candidate-')) {
            $expectedCode = switch ($name) { 'candidate-success' { 0 }; 'candidate-db-failed' { 37 }; default { 1 } }
            if ($resultCode -ne $expectedCode) { throw "${name}: expected exit $expectedCode, got $resultCode. $result" }
            $callsFile = Join-Path $caseRoot 'calls.txt'
            $calls = if (Test-Path -LiteralPath $callsFile) { Get-Content -LiteralPath $callsFile -Raw } else { '' }
            $owns = $name -notin @('candidate-missing', 'candidate-existing-scope', 'candidate-bad-revision')
            if ([bool]($calls -match ' down --volumes --remove-orphans') -ne $owns -or
                (-not $owns -and $calls -match 'compose .* (up|run) ')) { throw "${name}: improper resource ownership." }
            $githubOutput = Join-Path $caseRoot 'github-output.txt'
            if ((Test-Path -LiteralPath $githubOutput) -ne $owns -or
                ($owns -and (Get-Content -LiteralPath $githubOutput).Trim() -cne 'cleanup_owned=true')) {
                throw "${name}: incorrect CI cancellation ownership receipt."
            }
            if ($name -in @('candidate-missing', 'candidate-existing-scope', 'candidate-bad-revision')) {
                if ($name -ne 'candidate-bad-revision' -and $calls -match '(?m)^build ') { throw "${name}: rejected candidate reached build." }
            }
            $output = Join-Path $caseRoot 'tmp/output'
            $summaryPath = Join-Path $output 'summary.json'
            if ($name -in @('candidate-missing', 'candidate-existing-scope')) {
                if (Test-Path -LiteralPath $output) { throw "${name}: rejected candidate created output." }
            } else {
                $summary = Get-Content -LiteralPath $summaryPath -Raw | ConvertFrom-Json
                if ($summary.head -eq $summary.candidate -or -not $summary.worktree_clean -or
                    $summary.exit -ne $expectedCode -or $summary.archive_sha256 -notmatch '^[a-f0-9]{64}$') {
                    throw "${name}: incorrect caller or candidate summary."
                }
                if ((Test-Path -LiteralPath (Join-Path $output 'candidate-source')) -ne ($name -eq 'candidate-cleanup-remnant')) {
                    throw "${name}: incorrect sealed source lifetime."
                }
            }
            if ($name -eq 'candidate-success') {
                if ($summary.institution_last_line.Trim() -cne '11 passed (100s)' -or
                    $summary.end_head -cne $summary.head -or -not $summary.end_worktree_clean -or
                    $summary.stage_exits.backend_quality -ne 0 -or $summary.stage_exits.frontend_quality -ne 0 -or
                    $summary.stage_exits.media_resource -ne 0 -or $summary.stage_exits.auth_gateway -ne 0 -or
                    $summary.stage_exits.litellm_integration -ne 0 -or $summary.stage_exits.institution_db_role -ne 0 -or
                    $summary.stage_exits.institution_browser -ne 0 -or $summary.stage_exits.cleanup -ne 0) {
                    throw 'Candidate omitted an original Full stage or verification receipt.'
                }
            }
            if ($name -in @('candidate-noninternal', 'candidate-db-failed') -and
                $calls -match ' run --rm --no-deps institution-browser-quality') { throw "${name}: rejected institution reached the browser." }
            if ($name -eq 'candidate-cleanup-remnant' -and $summary.remaining_resources.container -ne 1) {
                throw 'Candidate did not certify cleanup counts.'
            }
            if ($name -in @('candidate-drift-head', 'candidate-drift-dirty')) {
                $headChanged = $name -eq 'candidate-drift-head'
                if (-not $summary.caller_state_error -or ($summary.end_head -cne $summary.head) -ne $headChanged -or
                    $summary.end_worktree_clean -ne $headChanged -or $summary.stage_exits.institution_browser -ne 0 -or
                    $summary.stage_exits.cleanup -ne 0) { throw "${name}: caller drift was not enforced." }
            }
            Write-Output "PASS $name"
            continue
        }
        if ($name.StartsWith('smoke-')) {
            $expected = switch ($name) { 'smoke-success' { 0 }; 'smoke-browser-failed' { 29 }; default { 1 } }
            if ($resultCode -ne $expected) { throw "${name}: expected exit $expected, got $resultCode. $result" }
            $callsPath = Join-Path $caseRoot 'calls.txt'
            $calls = if (Test-Path -LiteralPath $callsPath) { Get-Content -LiteralPath $callsPath -Raw } else { '' }
            $owns = $name -in @('smoke-success', 'smoke-browser-failed', 'smoke-noninternal')
            if ([bool]($calls -match ' down --volumes --remove-orphans') -ne $owns) { throw "${name}: incorrect scope cleanup." }
            if (-not $owns -and $calls -match ' (up|run) ') { throw "${name}: rejected preflight started a stack." }
            if ((Get-Content -LiteralPath (Join-Path $caseRoot 'outside/sentinel') -Raw).Trim() -ne 'keep') {
                throw "${name}: unrelated data changed."
            }
            if ($owns) {
                $output = Get-ChildItem -LiteralPath (Join-Path $caseRoot 'tmp/quality-contract') -Directory
                $summary = Get-Content -LiteralPath (Join-Path $output.FullName 'summary.json') -Raw | ConvertFrom-Json
                if ($summary.head -cne ('c' * 40) -or -not $summary.worktree_clean -or
                    $summary.end_head -cne $summary.head -or -not $summary.end_worktree_clean -or
                    $summary.exit -ne $expected -or $summary.cleanup_exit -ne 0) { throw "${name}: incorrect summary." }
                $files = @(Get-ChildItem -LiteralPath $output.FullName -Recurse -File -Force)
                if ($files.Name -match '(?:test-failed-1\.png$|trace\.zip$|^isolated\.env$)') { throw "${name}: disposable output retained." }
                $keptMedia = @($files | Where-Object Extension -in @('.mp4', '.srt')).Count
                if ($name -eq 'smoke-success' -and ($summary.passed -ne 3 -or $keptMedia -ne 2 -or 'poster.png' -notin $files.Name)) { throw 'Smoke lost verified media.' }
                if ($name -eq 'smoke-browser-failed' -and ('error-context.md' -notin $files.Name -or $keptMedia -ne 0 -or 'poster.png' -in $files.Name)) { throw 'Smoke did not retain only failure diagnostics.' }
                if ($name -eq 'smoke-noninternal' -and $calls -match ' run ') { throw 'Non-internal network admitted application services.' }
            }
            Write-Output "PASS $name"
            continue
        }
        $expectedCode = if ($name -eq 'failed') { 17 }
            elseif ($name -eq 'institution-start-failed') { 23 }
            elseif ($name -eq 'institution-browser-failed') { 29 }
            elseif ($name -eq 'institution-role-failed') { 37 }
            elseif ($name -in @('cleanup-failed', 'nonempty', 'child-link', 'owner-changed', 'invalid-id', 'institution-network-failed')) { 1 }
            else { 0 }
        if ($resultCode -ne $expectedCode) {
            throw "${name}: expected exit $expectedCode, got $resultCode. $result"
        }
        $output = if ($name -eq 'external') { Join-Path $caseRoot 'outside/output' }
            else { Join-Path $caseRoot 'tmp/output' }
        if ((Test-Path -LiteralPath $output) -ne ($name -ne 'offline-success')) {
            throw "${name}: unexpected output retention. $result"
        }
        if ((Get-Content -LiteralPath (Join-Path $caseRoot 'outside/sentinel') -Raw).Trim() -ne 'keep') {
            throw "${name}: unrelated data changed."
        }
        if ($name -eq 'nonempty') {
            if ((Get-Content -LiteralPath (Join-Path $output 'sentinel') -Raw).Trim() -ne 'keep') {
                throw 'Existing output was changed.'
            }
            if (Select-String -LiteralPath (Join-Path $caseRoot 'calls.txt') -Pattern ' build | down ') {
                throw 'Rejected preflight must not build or tear down resources.'
            }
        }
        $callsFile = Join-Path $caseRoot 'calls.txt'
        $calls = if (Test-Path -LiteralPath $callsFile) { Get-Content -LiteralPath $callsFile -Raw } else { '' }
        if ($name -in @('institution-start-failed', 'institution-network-failed', 'institution-role-failed') -and
            $calls -match ' run .*institution-browser-quality') {
            throw 'Failed institution startup must not execute browser tests.'
        }
        if ($name.StartsWith('institution-') -and $calls -notmatch ' down --volumes --remove-orphans') {
            throw 'Failed institution gate must reclaim its own resources.'
        }
        if ($name.StartsWith('offline-')) {
            if ($calls -notmatch '-p dramaforge-install-synthetic down --volumes --remove-orphans') {
                throw "${name}: owned install resources were not reclaimed."
            }
        } elseif ($expectedCode -eq 0) {
            $summary = Get-Content -LiteralPath (Join-Path $output 'summary.json') -Raw | ConvertFrom-Json
            if ($summary.head -cne ('f' * 40) -or -not $summary.worktree_clean -or $summary.candidate -or
                $summary.end_head -cne $summary.head -or -not $summary.end_worktree_clean -or
                $summary.input_kind -cne 'worktree' -or $summary.exit -ne 0 -or
                $summary.image_ids.backend -cne ('sha256:' + ('a' * 64)) -or
                $summary.image_ids.frontend -cne ('sha256:' + ('b' * 64)) -or
                $summary.stage_exits.institution_internal_network -ne 0 -or $summary.stage_exits.institution_db_role -ne 0 -or
                $summary.remaining_resources.container -ne 0) {
                throw 'Default Full omitted verified input, isolation or cleanup evidence.'
            }
            if ($name -eq 'success' -and @(Get-ChildItem -LiteralPath $output -Force).Count -ne 2) {
                throw 'Ordinary success retained more than its summary and owner marker.'
            }
            $position = -1
            foreach ($stage in @('run .* backend-quality', 'run .* frontend-quality',
                '--exit-code-from media-resource-quality', '--exit-code-from auth-gateway-integration-quality',
                '--exit-code-from litellm-integration-quality',
                'up .*--wait .*institution-api-quality', 'run .*institution-browser-quality')) {
                $match = [regex]::Match($calls, $stage)
                if (-not $match.Success -or $match.Index -le $position) { throw "${name}: missing or reordered stage $stage" }
                $position = $match.Index
            }
        }
        if ($name -eq 'child-link') {
            $summary = Get-Content -LiteralPath (Join-Path $output 'summary.json') -Raw | ConvertFrom-Json
            if ($summary.exit -ne 1 -or -not $summary.output_cleanup_error) {
                throw 'Failed output cleanup was reported as success.'
            }
        }
        if ($calls -match '(?m)^image (?:rm|prune)\b' -or $calls -match '--rmi') {
            throw "${name}: shared quality images must be retained."
        }
        Write-Output "PASS $name"
    }
} finally {
    # Remove only this harness's temporary fixtures, unlinking before recursion.
    $resolvedRoot = [IO.Path]::GetFullPath($testRoot)
    $expectedParent = [IO.Path]::GetFullPath([IO.Path]::GetTempPath()).TrimEnd('\', '/')
    if ((Split-Path -Parent $resolvedRoot).TrimEnd('\', '/') -ne $expectedParent -or
        (Split-Path -Leaf $resolvedRoot) -notmatch '^df-quality-lifecycle-[0-9a-f]{32}$') {
        throw 'Unsafe test cleanup path.'
    }
    if (Test-Path -LiteralPath $resolvedRoot) {
        $pending = [Collections.Generic.Stack[string]]::new()
        $pending.Push($resolvedRoot)
        while ($pending.Count -gt 0) {
            foreach ($entry in Get-ChildItem -LiteralPath $pending.Pop() -Force) {
                if ($entry.Attributes -band [IO.FileAttributes]::ReparsePoint) {
                    [IO.Directory]::Delete($entry.FullName)
                } elseif ($entry.PSIsContainer) { $pending.Push($entry.FullName) }
            }
        }
        Remove-Item -LiteralPath $resolvedRoot -Recurse -Force
    }
}

# Expected child failures must not become the test harness's exit status.
$global:LASTEXITCODE = 0
Write-Output 'All lifecycle scenarios passed.'
