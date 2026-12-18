param([string]$Scenario, [string]$ScenarioRoot)

$ErrorActionPreference = 'Stop'

if ($Scenario) {
    # Child process: execute the real entrypoint with synthetic Docker responses.
    $env:GITHUB_OUTPUT = $null
    $env:COMPOSE_PROJECT_NAME = 'df-quality-lifecycle-test'
    $env:QUALITY_BACKEND_IMAGE = 'prior-backend'
    $env:QUALITY_FRONTEND_IMAGE = 'prior-frontend'
    $env:QUALITY_PROXY_IMAGE = 'prior-proxy'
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
    $global:QualityLifecycleMemoryReads = 0
    $global:QualityLifecycleBrowserExits = @{}
    $global:QualityLifecycleDown = $false
    $global:QualityLifecycleTags = @{}
    $global:QualityLifecycleImages = @{}
    if ($Scenario -eq 'cached') {
        foreach ($service in 'auth-gateway-quality', 'litellm-quality', 'litellm-db-quality') {
            $global:QualityLifecycleImages[$service] = $true
        }
    }
    function Read-FixtureAvailableMemory {
        $global:QualityLifecycleMemoryReads++
        switch ($global:QualityLifecycleScenario) {
            'smoke-memory-low' { return 2047 }
            'frontend-after-main-cleanup' {
                if ($global:QualityLifecycleDown) { return 2048 }
                return 2047
            }
            { $_ -in @('candidate-frontend-memory-low', 'candidate-frontend-memory-low-db-failed') } {
                if ($global:QualityLifecycleMemoryReads -le 2) { return 2047 }
                return 2048
            }
            'candidate-institution-memory-low' {
                if ($global:QualityLifecycleMemoryReads -eq 1) { return 2048 }
                return 2047
            }
            'smoke-memory-depleted' {
                if ($global:QualityLifecycleMemoryReads % 2 -eq 0) { return 2047 }
                return 2048
            }
            # The first attempt is admitted; everything after it is refused.
            { $_ -in @('smoke-retry-stops-earlier', 'smoke-role-env-blocked') } {
                if ($global:QualityLifecycleMemoryReads -eq 1) { return 2048 }
                return 2047
            }
            'smoke-probe-failed' { return }
            default { return 2048 }
        }
    }
    function Get-CimInstance {
        return @{ AvailableMBytes = Read-FixtureAvailableMemory }
    }
    function Start-Sleep {
        param([int]$Seconds)
        Add-Content -LiteralPath $global:QualityLifecycleCallsPath -Value "sleep $Seconds"
    }
    function Get-Content {
        [CmdletBinding()]
        param([string[]]$LiteralPath, [switch]$Raw)
        if ($LiteralPath -ceq '/proc/meminfo') {
            $sample = Read-FixtureAvailableMemory
            if ($global:QualityLifecycleScenario -eq 'smoke-probe-failed') {
                # A missing reading must not reuse an earlier, sufficient-memory capture.
                $null = 'MemAvailable: 4194304 kB' -match '^MemAvailable:\s+([0-9]+)\s+kB$'
                Set-Variable -Name Matches -Scope 1 -Value $Matches
            }
            if ($null -ne $sample) { "MemAvailable: $($sample * 1024) kB" }
            return
        }
        Microsoft.PowerShell.Management\Get-Content @PSBoundParameters
    }
    function Select-String {
        [CmdletBinding()]
        param([string[]]$LiteralPath, [string[]]$Pattern, [switch]$Quiet)
        if ($Quiet -and $global:QualityLifecycleScenario -eq 'smoke-diagnostics-failed' -and
            (Split-Path -Leaf $LiteralPath[0]) -eq 'browser.log') {
            throw 'Injected diagnostics read failure.'
        }
        Microsoft.PowerShell.Utility\Select-String @PSBoundParameters
    }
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
        $env:QUALITY_PROXY_IMAGE = 'sha256:' + ('d' * 64)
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
        if ($command -match ' down --volumes --remove-orphans$') {
            $global:QualityLifecycleDown = $true
        }
        if ($args[0] -eq 'build') {
            $target = if ($command -match 'infra[\\/]litellm[\\/]Dockerfile') { 'proxy' }
                elseif ($command -match 'backend/Dockerfile') { 'backend' } else { 'frontend' }
            if ($target -eq 'frontend' -and $global:QualityLifecycleScenario -eq 'frontend-build-failed') {
                $global:LASTEXITCODE = 18
                return
            }
            $digit = @{backend = 'a'; frontend = 'b'; proxy = 'd'}[$target]
            $imageId = 'sha256:' + ($digit * 64)
            if ($target -eq 'backend') {
                Set-Content -LiteralPath (Join-Path $global:QualityLifecycleOutputPath 'openapi.json') -Value '{}'
            }
            for ($i = 0; $i -lt $args.Count; $i++) {
                if ($args[$i] -eq '-t') { $global:QualityLifecycleTags[$args[$i + 1]] = $imageId }
            }
        }
        if ($command -match '^image inspect --format \{\{\.Id\}\} (\S+)$') {
            $tag = $args[-1]
            if ($global:QualityLifecycleScenario -eq 'tag-reassigned' -and $tag -like 'dramaforge-backend-*') {
                return 'sha256:' + ('e' * 64)
            }
            if (-not $global:QualityLifecycleTags.ContainsKey($tag)) { $global:LASTEXITCODE = 1; return }
            return $global:QualityLifecycleTags[$tag]
        }
        if ($command -match '^image rm ') {
            if ($global:QualityLifecycleScenario -eq 'tag-cleanup-failed') { $global:LASTEXITCODE = 26 }
            return
        }
        if ($args[0] -eq 'compose' -and 'pull' -in $args) {
            # A warm runner has the images but no registry access. A cold runner
            # can only start the gateway and LiteLLM with explicitly fetched services.
            $missingOnly = $command -match ' pull --policy missing '
            foreach ($service in $args | Where-Object { $_ -like '*-quality' }) {
                if ($missingOnly -and $global:QualityLifecycleImages[$service]) { continue }
                if ($global:QualityLifecycleScenario -in @('cached', 'pull-failed', 'candidate-pull-failed', 'pull-cleanup-failed')) {
                    $global:LASTEXITCODE = 42
                    return
                }
                $global:QualityLifecycleImages[$service] = $true
            }
        }
        if ($command -match ' up .* --pull missing postgres-quality redis-quality minio-quality$') {
            if ($global:QualityLifecycleScenario -eq 'stateful-failed') { $global:LASTEXITCODE = 41 }
        } elseif ($args[0] -eq 'compose' -and $command -match ' (up|run) ') {
            if ($command -notmatch ' --pull never ' -or $env:QUALITY_PROXY_IMAGE -cne ('sha256:' + ('d' * 64))) {
                throw 'A runtime stage allowed a pull or used an unpinned proxy.'
            }
            if ($args[-1] -eq 'auth-gateway-integration-quality' -and -not $global:QualityLifecycleImages['auth-gateway-quality']) {
                throw 'Cold start without the gateway image.'
            }
            if ($args[-1] -eq 'litellm-integration-quality' -and
                (-not $global:QualityLifecycleImages['litellm-quality'] -or -not $global:QualityLifecycleImages['litellm-db-quality'])) {
                throw 'Cold start without LiteLLM or its database.'
            }
        }
        if ($command -match '^container ls .* --filter name=\^/') { return }
        if ($command -match '^container rm --force ') { return }
        if ($command -match '^container inspect ' -and $args[-1] -match '^(.*)-(frontend|institution)-browser-([12])$') {
            $browserExit = $global:QualityLifecycleBrowserExits[$args[-1]]
            if ($null -eq $browserExit) { throw 'Browser state was inspected without an admission.' }
            $oom = $global:QualityLifecycleScenario -eq 'smoke-oom-blocked' -or
                ($global:QualityLifecycleScenario -eq 'candidate-frontend-oom' -and $Matches[2] -eq 'frontend' -and $Matches[3] -eq '1')
            "$($Matches[1])|$(@{ OOMKilled = $oom; ExitCode = $browserExit; Status = 'exited' } | ConvertTo-Json -Compress)"
            return
        }
        if ($command -match '^network inspect .* (df-quality-[a-z0-9-]+-institution-[12])_institution-quality$') {
            $internal = if ($global:QualityLifecycleScenario -in @('smoke-noninternal', 'candidate-noninternal', 'institution-network-failed')) { 'false' } else { 'true' }
            "$internal|$($Matches[1])"
            return
        }
        if ($command -match ' run .*--name ([a-z0-9-]+)-(frontend|institution)-browser-([12]) (frontend-quality|institution-browser-quality)\b') {
            $scope = $Matches[1]
            $kind = $Matches[2]
            $number = [int]$Matches[3]
            $browser = "$scope-$kind-browser-$number"
            $isSmoke = $global:QualityLifecycleScenario.StartsWith('smoke-')
            if ($env:QUALITY_BACKEND_IMAGE -cne ('sha256:' + ('a' * 64)) -or
                $env:QUALITY_FRONTEND_IMAGE -cne ('sha256:' + ('b' * 64))) { throw 'Browser attempt changed immutable images.' }
            if ($isSmoke -and ($args[-3] -cne '/workspace/frontend/tests/institution/journey.spec.ts' -or
                $args[-2] -cne ('d' * 40) -or $args[-1] -cne '^/workspace/frontend/tests/institution/journey\.spec\.ts$')) {
                throw 'Smoke failed to anchor the spec selection and image blob.'
            }
            if ($isSmoke -and $args[-5].Contains("`r")) {
                throw 'Smoke passed a carriage return to the Linux shell.'
            }
            $browserMount = Join-Path $env:QUALITY_CONTRACT_DIR 'playwright-results'
            if (-not (Test-Path -LiteralPath $browserMount -PathType Container)) {
                throw 'Browser bind source must be created by the caller before Docker runs.'
            }
            if ($kind -eq 'institution' -and $IsLinux) {
                $mode = [string](stat -c '%a' -- $browserMount)
                if ($LASTEXITCODE -ne 0 -or $mode -cnotmatch '^[2367][0-7]{3}$') {
                    throw 'Institution bind source must inherit the caller group before Docker runs.'
                }
            }
            if ($kind -eq 'frontend' -and -not (Test-Path -LiteralPath (Join-Path $env:QUALITY_CONTRACT_DIR 'openapi.json'))) {
                throw 'Frontend browser check did not receive the exported OpenAPI contract.'
            }
            $testOutput = Join-Path $env:QUALITY_CONTRACT_DIR 'playwright-results/institution/journey'
            New-Item -ItemType Directory -Path $testOutput -Force | Out-Null
            foreach ($name in 'test-failed-1.png', 'episode-1.mp4', 'episode-1.srt', 'poster.png', 'error-context.md') {
                Set-Content -LiteralPath (Join-Path $testOutput $name) -Value 'fixture'
            }
            $trace = Join-Path $testOutput 'trace.zip'
            if ($global:QualityLifecycleScenario -in @('smoke-trace-recover', 'smoke-exit0-trace') -and $number -eq 1) {
                [IO.File]::WriteAllBytes($trace, [byte[]](0x50, 0x4b, 3, 4, 1, 2))
                if ($global:QualityLifecycleScenario -eq 'smoke-trace-recover') { $global:LASTEXITCODE = 1 }
            } else {
                $zip = [IO.Compression.ZipFile]::Open($trace, [IO.Compression.ZipArchiveMode]::Create)
                try {
                    $entry = $zip.CreateEntry('test.trace', [IO.Compression.CompressionLevel]::NoCompression)
                    $stream = $entry.Open()
                    try { $stream.Write([byte[]](1, 2, 3), 0, 3) } finally { $stream.Dispose() }
                } finally { $zip.Dispose() }
                if ($global:QualityLifecycleScenario -eq 'smoke-exit0-short-entry' -and $number -eq 1) {
                    # Keep the ZIP directory readable but claim more bytes than the entry contains.
                    $zipBytes = [IO.File]::ReadAllBytes($trace)
                    $directory = [BitConverter]::ToInt32($zipBytes, $zipBytes.Length - 22 + 16)
                    if ([BitConverter]::ToUInt32($zipBytes, $directory) -ne 0x02014b50) {
                        throw 'Native fixture did not produce a ZIP directory entry.'
                    }
                    [Array]::Copy([BitConverter]::GetBytes([uint32]32), 0, $zipBytes, $directory + 24, 4)
                    [IO.File]::WriteAllBytes($trace, $zipBytes)
                }
                if ($global:QualityLifecycleScenario -in @('smoke-oom-blocked', 'smoke-exit137')) { $global:LASTEXITCODE = 137 }
                if ($global:QualityLifecycleScenario -in @('smoke-browser-failed', 'institution-browser-failed') -and $kind -eq 'institution') { $global:LASTEXITCODE = 29 }
                if ($global:QualityLifecycleScenario -eq 'smoke-browser-failed') {
                    'Error: expected trace.zip: file is truncated'
                    '    Expected: "ENOMEM: not enough memory, read"'
                    '    AssertionError: expected Error: ENOMEM: not enough memory, read'
                }
                if ($global:QualityLifecycleScenario -eq 'candidate-frontend-oom' -and $kind -eq 'frontend' -and $number -eq 1) { $global:LASTEXITCODE = 137 }
                if ($global:QualityLifecycleScenario -in @('smoke-oom-recover', 'smoke-exit0-enomem') -and $number -eq 1) {
                    if ($global:QualityLifecycleScenario -eq 'smoke-oom-recover') {
                        $global:LASTEXITCODE = 1
                        'institution-browser-quality-1 | Error: browserContext._wrapApiCall: ENOMEM: not enough memory, read'
                    } else { 'npm error code ENOMEM' }
                }
                if ($global:QualityLifecycleScenario -eq 'smoke-exit0-trace-log' -and $number -eq 1) {
                    'Error: trace.zip: End of central directory record signature not found'
                }
                if ($global:QualityLifecycleScenario -eq 'candidate-image-drift' -and $kind -eq 'institution') {
                    $global:LASTEXITCODE = 1
                    'Error: apiRequestContext._wrapApiCall: ENOMEM: not enough memory, read'
                }
                if ($global:QualityLifecycleScenario -eq 'candidate-oom-caller-drift' -and $kind -eq 'institution') {
                    Set-Content -LiteralPath (Join-Path $ScenarioRoot 'operator-probe.txt') -Value 'appeared before retry'
                    $global:LASTEXITCODE = 1
                    'Error: apiRequestContext._wrapApiCall: ENOMEM: not enough memory, read'
                }
            }
            if ($kind -eq 'institution' -and $global:QualityLifecycleScenario -eq 'candidate-drift-dirty') {
                Set-Content -LiteralPath (Join-Path $ScenarioRoot 'operator-probe.txt') -Value 'appeared during the run'
            }
            if ($kind -eq 'institution' -and $global:QualityLifecycleScenario -eq 'candidate-drift-head') {
                git -C $ScenarioRoot -c user.name=Fixture -c user.email=fixture@example.invalid -c core.hooksPath=/dev/null commit --allow-empty --quiet -m drift
                if ($LASTEXITCODE -ne 0) { throw 'Cannot move caller HEAD during the fixture.' }
            }
            $global:QualityLifecycleBrowserExits[$browser] = $global:LASTEXITCODE
            if ($global:LASTEXITCODE -ne 0) { '  1 failed' }
            elseif ($global:QualityLifecycleScenario -eq 'candidate-browser-empty' -and $kind -eq 'institution') { 'No checks ran.' }
            elseif ($isSmoke) {
                '  3 passed (41s)'
                if ($global:QualityLifecycleScenario -eq 'smoke-success') { 'npm notice browser results saved' }
            }
            else { '  11 passed (100s)' }
            return
        }
        if ($global:QualityLifecycleScenario.StartsWith('candidate-')) {
            if ($command -match '^(container|network|volume) ls .*label=com\.docker\.compose\.project=df-quality-lifecycle-test') {
                if (($global:QualityLifecycleScenario -eq 'candidate-existing-scope' -and $args[0] -eq 'volume') -or
                    ($global:QualityLifecycleScenario -eq 'candidate-late-conflict' -and $global:QualityLifecycleTags.Count -and $args[0] -eq 'network') -or
                    ($global:QualityLifecycleScenario -eq 'candidate-cleanup-remnant' -and $global:QualityLifecycleDown -and $args[0] -eq 'container')) {
                    'earlier-resource'
                }
                return
            }
            if ($args[0] -eq 'build') {
                $root = Join-Path $global:QualityLifecycleOutputPath 'candidate-source'
                $context = if ($target -eq 'proxy') { Join-Path $root 'infra/litellm' } else { $root }
                if ($args[-1] -cne $context -or "org.opencontainers.image.revision=$global:QualityLifecycleCandidate" -notin $args -or
                    ($target -eq 'proxy' -and "DRAMAFORGE_SOURCE_COMMIT=$global:QualityLifecycleCandidate" -notin $args) -or
                    (Get-Content -LiteralPath (Join-Path $root 'input.txt')) -cne 'candidate bytes' -or
                    (Test-Path -LiteralPath (Join-Path $root '.env'))) { throw 'Candidate build consumed caller content.' }
                $iidIndex = [Array]::IndexOf($args, '--iidfile')
                Set-Content -LiteralPath $args[$iidIndex + 1] -Value $imageId -NoNewline
                return
            }
            if ($command.StartsWith('image inspect ')) {
                if ($global:QualityLifecycleScenario -eq 'candidate-wrong-id' -and $args[-1] -eq ('sha256:' + ('b' * 64))) {
                    "sha256:$('c' * 64)|$global:QualityLifecycleCandidate"
                    return
                }
                $revision = if ($global:QualityLifecycleScenario -eq 'candidate-bad-revision') { 'e' * 40 }
                    elseif ($global:QualityLifecycleScenario -eq 'candidate-proxy-mismatch' -and $args[-1] -eq ('sha256:' + ('d' * 64))) { $global:QualityLifecycleCallerHead }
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
            if ($command -notmatch '^compose --env-file .*isolated\.env --project-directory .*candidate-source -p df-quality-lifecycle-test(?:-institution-[12])? -f .*candidate-source[\\/]docker-compose\.quality\.yml ') {
                throw 'Candidate Compose read caller resources or .env.'
            }
            if ($env:QUALITY_BACKEND_IMAGE -cne ('sha256:' + ('a' * 64)) -or
                $env:QUALITY_FRONTEND_IMAGE -cne ('sha256:' + ('b' * 64))) { throw 'Candidate used unpinned images.' }
            if ($command -match ' ps -q ') { 'synthetic-container'; return }
            if ($command -match ' run --rm --no-deps --pull never backend-quality$') {
                Set-Content -LiteralPath (Join-Path $env:QUALITY_CONTRACT_DIR 'openapi.json') -Value '{}'
            }
            if ($command -match ' exec -T institution-api-quality ') {
                if ($command -notmatch 'pg_has_role' -or $command -notmatch 'has_database_privilege') {
                    throw 'Candidate omitted the database ownership and isolation checks.'
                }
                if ($global:QualityLifecycleScenario -in @('candidate-db-failed', 'candidate-frontend-memory-low-db-failed')) { $global:LASTEXITCODE = 37 }
                else { '{"role":"fixture"}' }
                return
            }
            if ($command -match ' run .*institution-bootstrap-quality$' -and $global:QualityLifecycleScenario -eq 'candidate-bootstrap-cancel') { $global:LASTEXITCODE = 130 }
            if ($command -match ' down --volumes --remove-orphans$') {
                $global:QualityLifecycleDown = $true
                if ($global:QualityLifecycleScenario -eq 'candidate-image-drift' -and
                    $command -match ' -p df-quality-lifecycle-test-institution-1 ') {
                    $env:QUALITY_FRONTEND_IMAGE = 'sha256:' + ('c' * 64)
                }
            }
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
            if ($command -notmatch '^compose --env-file .*isolated\.env .* -p df-quality-cccccccc-spec-[a-f0-9]{12}-institution-[12] ') {
                throw 'Smoke attempted to use an inherited or external resource scope.'
            }
            if ($command -match ' exec -T institution-api-quality ' -and
                $global:QualityLifecycleScenario -eq 'smoke-role-env-blocked') {
                # The probe died for an environmental reason; it is no product verdict.
                $global:LASTEXITCODE = 37
                'Error: ENOMEM: cannot allocate memory'
                return
            }
            if ($command -match ' up ' -and $command -notmatch 'up .*--no-build .*--pull never') {
                throw 'Smoke attempted to build or pull images.'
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
            $identity = if ($global:QualityLifecycleScenario -eq 'invalid-id') { 'not-an-image' } else { $imageId }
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
        if ($command -match ' down ' -and $global:QualityLifecycleScenario -in @('cleanup-failed', 'pull-cleanup-failed')) {
            $global:LASTEXITCODE = 19
        }
        if ($command -match ' down ' -and $global:QualityLifecycleScenario -eq 'frontend-cleanup-failed' -and
            $global:QualityLifecycleBrowserExits.Count -gt 0) {
            $global:LASTEXITCODE = 44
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
        if ($env:QUALITY_BACKEND_IMAGE -ne 'prior-backend' -or $env:QUALITY_FRONTEND_IMAGE -ne 'prior-frontend' -or
            $env:QUALITY_PROXY_IMAGE -ne 'prior-proxy') {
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
    if ($env:QUALITY_BACKEND_IMAGE -ne 'prior-backend' -or $env:QUALITY_FRONTEND_IMAGE -ne 'prior-frontend' -or
        $env:QUALITY_PROXY_IMAGE -ne 'prior-proxy') {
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
$scenarios += @('smoke-memory-low', 'smoke-memory-depleted', 'smoke-probe-failed', 'smoke-oom-recover',
    'smoke-trace-recover', 'smoke-oom-blocked', 'smoke-exit137', 'candidate-frontend-oom',
    'candidate-bootstrap-cancel', 'candidate-oom-caller-drift')
$scenarios += @('smoke-exit0-trace', 'smoke-exit0-enomem', 'smoke-diagnostics-failed', 'candidate-image-drift')
$scenarios += @('smoke-exit0-short-entry', 'smoke-exit0-trace-log',
    'candidate-frontend-memory-low', 'candidate-institution-memory-low', 'candidate-browser-empty',
    'candidate-frontend-memory-low-db-failed')
$scenarios += @('smoke-retry-stops-earlier', 'smoke-role-env-blocked')
$scenarios += @('cached', 'stateful-failed', 'frontend-after-main-cleanup', 'frontend-cleanup-failed', 'pull-failed', 'pull-cleanup-failed', 'frontend-build-failed', 'tag-reassigned',
    'tag-cleanup-failed', 'candidate-pull-failed', 'candidate-proxy-mismatch', 'candidate-wrong-id', 'candidate-late-conflict')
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
    $global:InstallerProxyId = 'sha256:' + ('c' * 64)
    $global:InstallerSourceId = $sourceId
    $global:InstallerCalls = [Collections.Generic.List[string]]::new()
    $global:InstallerFailure = ''
    Set-Content -LiteralPath (Join-Path $installRoot 'release.env') -Value @(
        'DRAMAFORGE_VERSION=fixture', "DRAMAFORGE_SOURCE_COMMIT=$sourceId",
        'DRAMAFORGE_BACKEND_IMAGE=backend:fixture', 'DRAMAFORGE_FRONTEND_IMAGE=frontend:fixture', 'DRAMAFORGE_PROXY_IMAGE=proxy:fixture',
        "DRAMAFORGE_BACKEND_IMAGE_ID=$global:InstallerBackendId", "DRAMAFORGE_FRONTEND_IMAGE_ID=$global:InstallerFrontendId", "DRAMAFORGE_PROXY_IMAGE_ID=$global:InstallerProxyId")
    New-Item -ItemType Directory -Path (Join-Path $installRoot 'scripts'), (Join-Path $installRoot 'infra/litellm'), (Join-Path $installRoot 'infra/postgres') -Force | Out-Null
    Set-Content -LiteralPath (Join-Path $installRoot 'docker-compose.yml') -Value 'name: fixture'
    foreach ($member in @('release-manifest.json', '.env.example', 'docker-compose.offline.yml', 'images.tar.gz',
        'scripts/release_contract.py', 'scripts/maintenance_cold_backup.py', 'scripts/upgrade_release.py', 'scripts/p0_backup_restore.py', 'scripts/evidence_context.py',
        'infra/litellm/config.yaml', 'infra/litellm/proxy_policy.py', 'infra/litellm/context_budget.py', 'infra/litellm/transport_policy.py', 'infra/postgres/init.sql')) {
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
            $id = if ($backend) { $global:InstallerBackendId } elseif ($args[-1] -in @('proxy:fixture', $global:InstallerProxyId)) { $global:InstallerProxyId } else { $global:InstallerFrontendId }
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
        if ($command -match ' config --format json$') { '{}'; return }
        if ($args[0] -eq 'run' -and '--check-compose' -in $args) {
            if ($args[7] -cne $global:InstallerBackendId -or $args[-3] -cne $global:InstallerFrontendId -or $args[-1] -cne $global:InstallerProxyId) {
                throw 'Installer checked Compose using the wrong images.'
            }
            if ($global:InstallerFailure -eq 'wrong-config') { $global:LASTEXITCODE = 9 }
            return
        }
        if ($command -match ' up -d --no-build --pull never --wait --wait-timeout 180$') {
            if ($env:DRAMAFORGE_BACKEND_IMAGE -cne $global:InstallerBackendId -or
                $env:DRAMAFORGE_FRONTEND_IMAGE -cne $global:InstallerFrontendId -or
                $env:DRAMAFORGE_PROXY_IMAGE -cne $global:InstallerProxyId) {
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
        "DRAMAFORGE_BACKEND_IMAGE=$global:InstallerBackendId", "DRAMAFORGE_FRONTEND_IMAGE=$global:InstallerFrontendId", "DRAMAFORGE_PROXY_IMAGE=$global:InstallerProxyId")) {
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

    function Assert-QualityTagOwnership([string]$Name, [string]$Calls) {
        # Derive the allowed removals from this invocation's builds, never the
        # project name. Failed builds and tags now pointing elsewhere are excluded.
        $expected = @()
        foreach ($build in [regex]::Matches($Calls, '(?m)^build [^\r\n]*')) {
            if ($build.Value -cnotmatch ' -t dramaforge-(backend|frontend|proxy)-quality:local -t (dramaforge-\1-quality:df-quality-[a-f0-9]{32}) ') {
                throw "${Name}: build did not retain both shared and private references."
            }
            $target = $Matches[1]
            $tag = $Matches[2]
            if ($Name -in @('failed', 'invalid-id') -or ($Name -eq 'frontend-build-failed' -and $target -eq 'frontend') -or
                ($Name -eq 'tag-reassigned' -and $target -eq 'backend')) { continue }
            $expected += "image rm $tag"
        }
        $dropped = @([regex]::Matches($Calls, '(?m)^image (?:rm|prune)[^\r\n]*') |
            ForEach-Object { $_.Value.Trim() })
        if ($Calls -match '--rmi|(?m)^(?:rmi|system prune) ' -or
            (($expected | Sort-Object) -join ',') -cne (($dropped | Sort-Object) -join ',')) {
            throw "${Name}: unexpected image cleanup. Expected [$expected], got [$dropped]."
        }
        if ($dropped.Count -and $Calls.IndexOf($dropped[0]) -lt $Calls.LastIndexOf(' down --volumes')) {
            throw "${Name}: image tags released before Compose cleanup."
        }
    }

    function Assert-QualityImagePreparation([string]$Name, [string]$Calls, $Summary) {
        $pulls = [regex]::Matches($Calls, '(?m)^compose [^\r\n]* pull [^\r\n]*')
        $start = $Calls.IndexOf(' up -d --no-build --pull missing postgres-quality redis-quality minio-quality')
        if ($start -lt 0 -or $pulls.Count -ne 1 -or $pulls[0].Index -le $start -or
            $pulls[0].Value -notmatch ' pull --policy missing auth-gateway-quality litellm-quality litellm-db-quality$') {
            throw "${Name}: unexpected third-party image preparation."
        }
        if ($Name -in @('pull-failed', 'candidate-pull-failed', 'pull-cleanup-failed', 'candidate-proxy-mismatch')) {
            $badProxy = $Name -eq 'candidate-proxy-mismatch'
            $cleanupFailed = $Name -eq 'pull-cleanup-failed'
            $exit = if ($badProxy) { 1 } else { 42 }
            if ($Summary.outcome -ne 'failed' -or $Summary.exit -ne $exit -or
                $Summary.execution_stages.image_pull -ne $(if ($badProxy) { 0 } else { 42 }) -or
                $Summary.execution_stages.cleanup -ne $(if ($cleanupFailed) { 19 } else { 0 }) -or
                [bool]$Summary.cleanup_error -ne $cleanupFailed -or
                [regex]::Matches($Calls, ' down --volumes --remove-orphans').Count -ne 1 -or
                $Calls.Substring($pulls[0].Index) -match ' (up|run) ' -or
                @($Summary.product_checks.PSObject.Properties.Value | Where-Object outcome -ne 'not_run').Count -or
                ($badProxy -and $Summary.execution_stages.proxy_image_identity -ne 1) -or
                (-not $badProxy -and $Calls -match 'proxy\.iid')) {
                throw "${Name}: failed preparation lost its exit, skipped owned cleanup or reached product tests."
            }
            return
        }
        $firstTest = $Calls.IndexOf(' run --rm --no-deps --pull never backend-quality')
        if ($firstTest -le $pulls[0].Index -or $Summary.execution_stages.image_pull -ne 0 -or
            $Summary.image_ids.proxy -cne ('sha256:' + ('d' * 64)) -or
            $Summary.browser_groups.frontend.attempts[0].image_ids.proxy -cne $Summary.image_ids.proxy -or
            $Summary.browser_groups.institution.attempts[0].image_ids.proxy -cne $Summary.image_ids.proxy) {
            throw "${Name}: preparation did not pin the proxy before tests."
        }
        foreach ($target in 'backend', 'frontend', 'proxy') {
            $identity = $Summary.image_ids.$target
            if ($Summary.execution_stages."${target}_image_identity" -ne 0 -or
                $Calls.Substring(0, $firstTest) -notmatch ('image inspect .*revision.* ' + [regex]::Escape($identity))) {
                throw "${Name}: the $target image was not verified before tests."
            }
        }
    }

    foreach ($name in $scenarios) {
        $caseRoot = Join-Path $testRoot $name
        New-Item -ItemType Directory -Path (Join-Path $caseRoot 'scripts') -Force | Out-Null
        Copy-Item -LiteralPath (Join-Path $repoRoot 'scripts/run_quality_in_docker.ps1') -Destination (Join-Path $caseRoot 'scripts')
        $smokeScript = Join-Path $caseRoot 'scripts/run_institution_checks.ps1'
        Copy-Item -LiteralPath (Join-Path $repoRoot 'scripts/run_institution_checks.ps1') -Destination $smokeScript
        if ($name -eq 'smoke-success') {
            # Reproduce a Windows checkout even when this test runs on Linux.
            $smokeSource = [IO.File]::ReadAllText($smokeScript)
            [IO.File]::WriteAllText($smokeScript, ($smokeSource -replace '\r?\n', "`r`n"))
        }
        Copy-Item -LiteralPath (Join-Path $repoRoot 'scripts/quality_output.ps1') -Destination (Join-Path $caseRoot 'scripts')
        Copy-Item -LiteralPath (Join-Path $repoRoot 'scripts/quality_browser.ps1') -Destination (Join-Path $caseRoot 'scripts')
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
            $expectedCode = switch ($name) {
                'candidate-success' { 0 }
                'candidate-frontend-oom' { 0 }
                'candidate-pull-failed' { 42 }
                { $_ -in @('candidate-db-failed', 'candidate-frontend-memory-low-db-failed') } { 37 }
                { $_ -in @('candidate-frontend-memory-low', 'candidate-institution-memory-low') } { 75 }
                'candidate-bootstrap-cancel' { 130 }
                default { 1 }
            }
            if ($resultCode -ne $expectedCode) { throw "${name}: expected exit $expectedCode, got $resultCode. $result" }
            $callsFile = Join-Path $caseRoot 'calls.txt'
            $calls = if (Test-Path -LiteralPath $callsFile) { Get-Content -LiteralPath $callsFile -Raw } else { '' }
            $owns = $name -notin @('candidate-missing', 'candidate-existing-scope', 'candidate-bad-revision',
                'candidate-wrong-id', 'candidate-late-conflict')
            if ([bool]($calls -match ' down --volumes --remove-orphans') -ne $owns -or
                (-not $owns -and $calls -match 'compose .* (pull|up|run) ')) { throw "${name}: improper resource ownership." }
            Assert-QualityTagOwnership $name $calls
            $githubOutput = Join-Path $caseRoot 'github-output.txt'
            if ((Test-Path -LiteralPath $githubOutput) -ne $owns -or
                ($owns -and 'cleanup_owned=true' -notin (Get-Content -LiteralPath $githubOutput))) {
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
                if ($summary.head -eq $summary.candidate -or $summary.oci_revision -cne $summary.candidate -or -not $summary.worktree_clean -or
                    $summary.exit -ne $expectedCode -or $summary.archive_sha256 -notmatch '^[a-f0-9]{64}$') {
                    throw "${name}: incorrect caller or candidate summary."
                }
                if ((Test-Path -LiteralPath (Join-Path $output 'candidate-source')) -ne ($name -eq 'candidate-cleanup-remnant')) {
                    throw "${name}: incorrect sealed source lifetime."
                }
            }
            if ($name -in @('candidate-success', 'candidate-frontend-oom', 'candidate-pull-failed', 'candidate-proxy-mismatch')) {
                Assert-QualityImagePreparation $name $calls $summary
            }
            if (($name -eq 'candidate-bad-revision' -and $summary.execution_stages.backend_image_identity -ne 1) -or
                ($name -eq 'candidate-wrong-id' -and $summary.execution_stages.frontend_image_identity -ne 1) -or
                ($name -eq 'candidate-late-conflict' -and $summary.error -notmatch 'already has network resources')) {
                throw "${name}: expected preflight refusal was not recorded."
            }
            if ($name -in @('candidate-success', 'candidate-frontend-oom')) {
                if ($summary.outcome -ne 'passed' -or $summary.institution_last_line.Trim() -cne '11 passed (100s)' -or
                    $summary.end_head -cne $summary.head -or -not $summary.end_worktree_clean -or
                    $summary.product_checks.backend_quality.outcome -ne 'passed' -or $summary.product_checks.frontend_quality.outcome -ne 'passed' -or
                    $summary.product_checks.media_resource.outcome -ne 'passed' -or $summary.product_checks.auth_gateway.outcome -ne 'passed' -or
                    $summary.product_checks.litellm_integration.outcome -ne 'passed' -or $summary.product_checks.institution_db_role.outcome -ne 'passed' -or
                    $summary.product_checks.institution_browser.outcome -ne 'passed' -or $summary.execution_stages.cleanup -ne 0) {
                    throw 'Candidate omitted an original Full stage or verification receipt.'
                }
            }
            if ($name -in @('candidate-noninternal', 'candidate-db-failed', 'candidate-frontend-memory-low-db-failed') -and
                $calls -match ' run .*--name .* institution-browser-quality') { throw "${name}: rejected institution reached the browser." }
            if ($name -eq 'candidate-cleanup-remnant' -and $summary.remaining_resources.container -ne 1) {
                throw 'Candidate did not certify cleanup counts.'
            }
            if ($name -in @('candidate-drift-head', 'candidate-drift-dirty')) {
                $headChanged = $name -eq 'candidate-drift-head'
                if (-not $summary.caller_state_error -or ($summary.end_head -cne $summary.head) -ne $headChanged -or
                    $summary.end_worktree_clean -ne $headChanged -or $summary.product_checks.institution_browser.outcome -ne 'passed' -or
                    $summary.execution_stages.cleanup -ne 0) { throw "${name}: caller drift was not enforced." }
            }
            if ($name -eq 'candidate-frontend-oom') {
                $attempts = $summary.browser_groups.frontend.attempts
                if ($attempts.Count -ne 2 -or $attempts[0].outcome -ne 'inconclusive' -or
                    'container_oom_killed' -notin $summary.environment_probes.frontend[0].reasons -or $attempts[1].outcome -ne 'passed' -or
                    $attempts[0].image_ids.frontend -ne $attempts[1].image_ids.frontend -or
                    [regex]::Matches($calls,' run --rm --no-deps --pull never backend-quality').Count -ne 1 -or
                    $summary.browser_groups.institution.attempts.Count -ne 1 -or
                    'browser_environment_retry=true' -notin (Get-Content -LiteralPath $githubOutput) -or
                    -not (Test-Path -LiteralPath (Join-Path $output 'playwright-results/frontend-attempt-1/browser.log'))) {
                    throw 'Full failed to preserve the first browser OOM or repeated a passed gate.'
                }
            }
            if ($expectedCode -eq 75) {
                if ([regex]::Matches($calls, '(?m)^sleep 60\r?$').Count -ne 1) {
                    throw 'Environmental retry did not wait once for resource reclamation.'
                }
                $kind = if ($name -eq 'candidate-frontend-memory-low') { 'frontend' } else { 'institution' }
                $check = if ($kind -eq 'frontend') { 'frontend_quality' } else { 'institution_browser' }
                $group = $summary.browser_groups.$kind
                $probes = $summary.environment_probes.$kind
                if ($summary.outcome -ne 'inconclusive' -or $group.outcome -ne 'inconclusive' -or
                    $summary.product_checks.$check.outcome -ne 'inconclusive' -or $null -ne $summary.product_checks.$check.exit -or
                    $group.attempts.Count -ne 2 -or $probes.Count -ne 2 -or
                    @($group.attempts | Where-Object browser_started).Count -or
                    @($probes | Where-Object { 'memory_below_minimum' -notin $_.reasons }).Count -or
                    $calls -match " run .*${kind}-browser-[12] " -or
                    $summary.product_checks.litellm_integration.outcome -ne 'passed' -or
                    @($summary.product_checks.PSObject.Properties.Value | Where-Object outcome -eq 'failed').Count) {
                    throw "${name}: the environment blocked browser admission or tainted product results. $result"
                }
                if ($kind -eq 'frontend' -and $summary.product_checks.institution_browser.outcome -ne 'passed') {
                    throw 'Frontend memory probes suppressed independent institution checks.'
                }
            }
            if ($name -eq 'candidate-frontend-memory-low-db-failed' -and ($summary.outcome -ne 'failed' -or
                $summary.product_checks.frontend_quality.outcome -ne 'inconclusive' -or
                $summary.product_checks.institution_db_role.outcome -ne 'failed' -or
                $summary.product_checks.institution_db_role.exit -ne 37 -or
                $summary.product_checks.institution_browser.outcome -ne 'not_run')) {
                throw 'An earlier environment probe obscured a later product failure.'
            }
            if ($name -eq 'candidate-browser-empty' -and ($summary.outcome -ne 'failed' -or
                $summary.browser_groups.institution.attempts[0].browser_exit -ne 0 -or
                $summary.product_checks.institution_browser.outcome -ne 'not_completed')) {
                throw 'An empty browser run was recorded as a successful Full.'
            }
            if ($name -eq 'candidate-bootstrap-cancel') {
                $attempt = $summary.browser_groups.institution.attempts[0]
                if ($attempt.browser_started -or $attempt.cleanup_exit -ne 0 -or
                    $summary.browser_groups.institution.attempts.Count -ne 1 -or
                    'institution_project_1=df-quality-lifecycle-test-institution-1' -notin (Get-Content -LiteralPath $githubOutput) -or
                    $calls -notmatch '-p df-quality-lifecycle-test-institution-1 .* down --volumes --remove-orphans') {
                    throw 'The interrupted setup did not grant or perform its exact child cleanup.'
                }
            }
            if ($name -eq 'candidate-oom-caller-drift') {
                $group = $summary.browser_groups.institution
                if ($group.outcome -ne 'caller_changed' -or $group.attempts.Count -ne 1 -or
                    $group.attempts[0].outcome -ne 'inconclusive' -or $group.attempts[0].cleanup_exit -ne 0 -or
                    $group.retry_caller.end_worktree_clean -ne $false -or $calls -match '-p df-quality-lifecycle-test-institution-2 ') {
                    throw 'The environmental retry ran against changed caller inputs.'
                }
            }
            if ($name -eq 'candidate-image-drift') {
                $group = $summary.browser_groups.institution
                if ($group.outcome -ne 'image_identity_changed' -or $group.attempts.Count -ne 1 -or
                    $group.image_ids.frontend -cne $group.attempts[0].image_ids.frontend -or
                    $group.attempts[0].cleanup_exit -ne 0 -or $calls -match '-p df-quality-lifecycle-test-institution-2 ') {
                    throw 'The environmental retry ran with a changed frontend image.'
                }
            }
            Write-Output "PASS $name"
            continue
        }
        if ($name.StartsWith('smoke-')) {
            $expected = switch ($name) {
                { $_ -in @('smoke-success','smoke-oom-recover','smoke-trace-recover') -or $_.StartsWith('smoke-exit0-') } { 0 }
                { $_ -in @('smoke-memory-low','smoke-memory-depleted','smoke-probe-failed','smoke-oom-blocked',
                    'smoke-retry-stops-earlier','smoke-role-env-blocked') } { 75 }
                'smoke-browser-failed' { 29 }
                'smoke-exit137' { 137 }
                default { 1 }
            }
            if ($resultCode -ne $expected) { throw "${name}: expected exit $expected, got $resultCode. $result" }
            $callsPath = Join-Path $caseRoot 'calls.txt'
            $calls = if (Test-Path -LiteralPath $callsPath) { Get-Content -LiteralPath $callsPath -Raw } else { '' }
            $owns = $name -notin @('smoke-resources-owned', 'smoke-spec-escape', 'smoke-parent-link', 'smoke-memory-low', 'smoke-probe-failed')
            if ([bool]($calls -match ' down --volumes --remove-orphans') -ne $owns) { throw "${name}: incorrect scope cleanup." }
            if (-not $owns -and $calls -match ' (up|run) ') { throw "${name}: rejected preflight started a stack." }
            if ((Get-Content -LiteralPath (Join-Path $caseRoot 'outside/sentinel') -Raw).Trim() -ne 'keep') {
                throw "${name}: unrelated data changed."
            }
            if ($owns -or $expected -eq 75) {
                $output = Get-ChildItem -LiteralPath (Join-Path $caseRoot 'tmp/quality-contract') -Directory
                $summary = Get-Content -LiteralPath (Join-Path $output.FullName 'summary.json') -Raw | ConvertFrom-Json
                if ($summary.head -cne ('c' * 40) -or -not $summary.worktree_clean -or
                    $summary.end_head -cne $summary.head -or -not $summary.end_worktree_clean -or
                    $summary.exit -ne $expected -or ($owns -and $summary.cleanup_exit -ne 0)) { throw "${name}: incorrect summary." }
                $files = @(Get-ChildItem -LiteralPath $output.FullName -Recurse -File -Force)
                if ($files.Name -match '(?:test-failed-1\.png$|trace\.zip$|^isolated\.env$)') { throw "${name}: disposable output retained." }
                $keptMedia = @($files | Where-Object Extension -in @('.mp4', '.srt')).Count
                if ($expected -eq 0 -and ($summary.product_checks.institution_browser.outcome -ne 'passed' -or $summary.passed -ne 3 -or $keptMedia -ne 2 -or 'poster.png' -notin $files.Name)) { throw 'Smoke lost verified media.' }
                if ($name -eq 'smoke-browser-failed' -and ('error-context.md' -notin $files.Name -or $keptMedia -ne 0 -or 'poster.png' -in $files.Name)) { throw 'Smoke did not retain only failure diagnostics.' }
                if ($name -eq 'smoke-noninternal' -and $calls -match ' run ') { throw 'Non-internal network admitted application services.' }
                $attempts = $summary.attempts
                $probes = $summary.environment_probes
                if ($name -eq 'smoke-success' -and ($attempts[0].browser_last_line -cne 'npm notice browser results saved' -or
                    $attempts[0].passed -ne 3)) { throw 'Browser log tail hid the passing test count.' }
                if ($expected -eq 75 -and ($summary.outcome -ne 'inconclusive' -or $attempts.Count -ne 2 -or $summary.passed -ne 0 -or
                    $summary.product_checks.institution_browser.outcome -ne 'inconclusive' -or
                    $null -ne $summary.product_checks.institution_browser.exit)) {
                    throw "${name}: two environment-blocked runs did not produce an inconclusive product check."
                }
                if ($name -in @('smoke-memory-low', 'smoke-memory-depleted', 'smoke-probe-failed')) {
                    $why = if ($name -eq 'smoke-probe-failed') { 'memory_probe_failed' } else { 'memory_below_minimum' }
                    if ($calls -match ' run .*--name .* institution-browser-quality' -or $attempts[0].browser_started -or
                        $attempts[1].browser_started) { throw "${name}: memory preflight admitted a browser." }
                    if ($why -notin $probes[0].reasons -or $why -notin $probes[1].reasons) {
                        $actualReasons = @($probes | ForEach-Object { @($_.reasons) -join ', ' }) -join '; '
                        throw "${name}: expected '$why' in both refusal reasons, got [$actualReasons]."
                    }
                    if ($name -eq 'smoke-memory-depleted' -and ($probes[0].memory_checks.Count -ne 2 -or
                        $probes[0].memory_checks[0].available_mib -ne 2048 -or $probes[0].memory_checks[1].available_mib -ne 2047)) {
                        throw 'Institution did not recheck memory after dependencies and role were ready.'
                    }
                }
                if ($name -eq 'smoke-memory-low' -and ($summary.product_checks.institution_internal_network.outcome -ne 'not_run' -or
                    $summary.product_checks.institution_db_role.outcome -ne 'not_run')) {
                    throw 'A run that never started reported a stage check.'
                }
                if ($name -eq 'smoke-memory-depleted' -and ($summary.product_checks.institution_internal_network.outcome -ne 'passed' -or
                    $summary.product_checks.institution_db_role.outcome -ne 'passed')) {
                    throw 'Stages that passed before browser admission were not reported as passed.'
                }
                if ($name -eq 'smoke-retry-stops-earlier' -and ($calls -match ' run .*--name .* institution-browser-quality' -or
                    $attempts[0].browser_started -or $attempts[1].browser_started -or
                    $attempts[0].stages.institution_db_role -ne 0 -or @($attempts[1].stages.PSObject.Properties).Count -or
                    'memory_below_minimum' -notin $probes[0].reasons -or 'memory_below_minimum' -notin $probes[1].reasons -or
                    $summary.product_checks.institution_internal_network.outcome -ne 'passed' -or
                    $summary.product_checks.institution_internal_network.exit -ne 0 -or
                    $summary.product_checks.institution_db_role.outcome -ne 'passed' -or
                    $summary.product_checks.institution_db_role.exit -ne 0)) {
                    throw 'A retry that stopped first hid the stages the earlier attempt had passed.'
                }
                if ($name -eq 'smoke-role-env-blocked' -and ($attempts[0].exit -ne 37 -or
                    $attempts[0].stages.institution_db_role -ne 37 -or 'memory_error_log' -notin $probes[0].reasons -or
                    $attempts[0].browser_started -or $attempts[1].browser_started -or
                    $summary.product_checks.institution_internal_network.outcome -ne 'passed' -or
                    $summary.product_checks.institution_db_role.outcome -ne 'inconclusive' -or
                    $null -ne $summary.product_checks.institution_db_role.exit)) {
                    throw 'An environment-blocked role probe became a product result or hid the passed stage.'
                }
                if ($name -in @('smoke-oom-recover', 'smoke-trace-recover', 'smoke-oom-blocked') -or $name.StartsWith('smoke-exit0-')) {
                    $why = switch ($name) {
                        { $_ -in @('smoke-oom-recover','smoke-exit0-enomem') } { 'memory_error_log' }
                        { $_ -in @('smoke-trace-recover','smoke-exit0-trace','smoke-exit0-short-entry') } { 'trace_zip_invalid' }
                        'smoke-exit0-trace-log' { 'trace_truncated_log' }
                        default { 'container_oom_killed' }
                    }
                    if ($attempts.Count -ne 2 -or $attempts[0].outcome -ne 'inconclusive' -or $why -notin $probes[0].reasons -or
                        $attempts[0].project -eq $attempts[1].project -or $attempts[0].image_ids.frontend -ne $attempts[1].image_ids.frontend -or
                        $attempts[0].cleanup_exit -ne 0 -or $attempts[1].cleanup_exit -ne 0 -or
                        -not (Test-Path -LiteralPath (Join-Path $output.FullName 'playwright-results/institution-attempt-1/browser.log')) -or
                        -not (Test-Path -LiteralPath (Join-Path $output.FullName 'playwright-results/institution-attempt-1/playwright-results/institution/journey/error-context.md'))) {
                        throw "${name}: missing isolated retry or original diagnostics."
                    }
                    if ($name.StartsWith('smoke-exit0-') -and ($attempts[0].browser_exit -ne 0 -or $attempts[0].exit -eq 0)) {
                        throw "${name}: reported browser success overrode actual environmental evidence."
                    }
                }
                if ($name -in @('smoke-exit137', 'smoke-browser-failed') -and
                    ($attempts.Count -ne 1 -or $summary.outcome -ne 'product_failed' -or
                        $summary.product_checks.institution_browser.outcome -ne 'failed' -or
                        $summary.product_checks.institution_browser.exit -ne $expected -or $probes[0].reasons.Count)) {
                    throw 'An ordinary failure, without runtime memory or trace evidence, was retried.'
                }
                if ($name -eq 'smoke-diagnostics-failed' -and ($attempts.Count -ne 1 -or
                    $summary.outcome -ne 'diagnostics_failed' -or $summary.passed -ne 0 -or
                    $attempts[0].browser_exit -ne 0 -or -not $attempts[0].diagnostics_error -or
                    $probes[0].reasons.Count)) {
                    throw 'Unreadable diagnostics counted as a pass or an environmental retry.'
                }
            }
            Write-Output "PASS $name"
            continue
        }
        $expectedCode = if ($name -eq 'failed') { 17 }
            elseif ($name -eq 'frontend-build-failed') { 18 }
            elseif ($name -eq 'stateful-failed') { 41 }
            elseif ($name -in @('pull-failed', 'pull-cleanup-failed')) { 42 }
            elseif ($name -eq 'institution-start-failed') { 23 }
            elseif ($name -eq 'institution-browser-failed') { 29 }
            elseif ($name -eq 'institution-role-failed') { 37 }
            elseif ($name -in @('cleanup-failed', 'frontend-cleanup-failed', 'nonempty', 'child-link', 'owner-changed', 'invalid-id', 'institution-network-failed')) { 1 }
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
        }
        $callsFile = Join-Path $caseRoot 'calls.txt'
        $calls = if (Test-Path -LiteralPath $callsFile) { Get-Content -LiteralPath $callsFile -Raw } else { '' }
        $githubOutput = Join-Path $caseRoot 'github-output.txt'
        if ($name -in @('nonempty', 'failed', 'frontend-build-failed', 'invalid-id') -and
            ($calls -match '(?m)^compose ' -or (Test-Path -LiteralPath $githubOutput) -or
                ($name -eq 'nonempty' -and $calls -match '(?m)^build '))) {
            throw "${name}: rejected preflight or build claimed resources."
        }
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
        } elseif ($name -eq 'frontend-cleanup-failed') {
            $summary = Get-Content -LiteralPath (Join-Path $output 'summary.json') -Raw | ConvertFrom-Json
            $attempt = $summary.browser_groups.frontend.attempts[0]
            if ($summary.execution_stages.cleanup -ne 0 -or $attempt.cleanup_exit -ne 44 -or
                -not $attempt.cleanup_error -or $summary.exit -ne 1 -or
                [regex]::Matches($calls, ' down --volumes --remove-orphans').Count -ne 2 -or
                $calls -match 'up .*institution-api-quality') {
                throw 'Frontend cleanup failure lost its exit, repeated cleanup or started institution checks.'
            }
        } elseif ($name -in @('stateful-failed', 'cleanup-failed')) {
            $summary = Get-Content -LiteralPath (Join-Path $output 'summary.json') -Raw | ConvertFrom-Json
            if ($summary.exit -ne $expectedCode -or [regex]::Matches($calls, ' down --volumes --remove-orphans').Count -ne 1 -or
                'cleanup_owned=true' -notin (Get-Content -LiteralPath $githubOutput) -or
                ($name -eq 'stateful-failed' -and ($summary.execution_stages.stateful_start -ne 41 -or
                    $summary.execution_stages.cleanup -ne 0 -or $calls -match ' (pull|run) ')) -or
                ($name -eq 'cleanup-failed' -and $summary.execution_stages.cleanup -ne 19)) {
                throw "${name}: missing or repeated cleanup, or failure exit lost."
            }
        } elseif ($name -in @('pull-failed', 'pull-cleanup-failed')) {
            $summary = Get-Content -LiteralPath (Join-Path $output 'summary.json') -Raw | ConvertFrom-Json
            Assert-QualityImagePreparation $name $calls $summary
            if ('cleanup_owned=true' -notin (Get-Content -LiteralPath $githubOutput)) {
                throw "${name}: stateful startup omitted CI cleanup ownership."
            }
        } elseif ($expectedCode -eq 0) {
            $summary = Get-Content -LiteralPath (Join-Path $output 'summary.json') -Raw | ConvertFrom-Json
            Assert-QualityImagePreparation $name $calls $summary
            if ($summary.head -cne ('f' * 40) -or -not $summary.worktree_clean -or $summary.candidate -or
                $summary.end_head -cne $summary.head -or -not $summary.end_worktree_clean -or
                $summary.input_kind -cne 'worktree' -or $summary.exit -ne 0 -or
                $summary.image_ids.backend -cne ('sha256:' + ('a' * 64)) -or
                $summary.image_ids.frontend -cne ('sha256:' + ('b' * 64)) -or
                $summary.product_checks.institution_internal_network.outcome -ne 'passed' -or $summary.product_checks.institution_db_role.outcome -ne 'passed' -or
                $summary.remaining_resources.container -ne 0) {
                throw 'Default Full omitted verified input, isolation or cleanup evidence.'
            }
            if ($name -eq 'success' -and @(Get-ChildItem -LiteralPath $output -Force).Count -ne 2) {
                throw 'Ordinary success retained more than its summary and owner marker.'
            }
            $position = -1
            foreach ($stage in @('run .* backend-quality',
                '--exit-code-from media-resource-quality', '--exit-code-from auth-gateway-integration-quality',
                '--exit-code-from litellm-integration-quality', ' down --volumes --remove-orphans', 'run .* frontend-quality',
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
        Assert-QualityTagOwnership $name $calls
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
