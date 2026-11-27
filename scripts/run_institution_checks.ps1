param([Parameter(Mandatory)][string]$Spec)

$ErrorActionPreference = 'Stop'
$PSNativeCommandUseErrorActionPreference = $false
$repoRoot = [IO.Path]::GetFullPath((Split-Path -Parent $PSScriptRoot))
. (Join-Path $PSScriptRoot 'quality_output.ps1')

$institution = [IO.Path]::GetFullPath((Join-Path $repoRoot 'frontend/tests/institution'))
$specPath = [IO.Path]::GetFullPath($(if ([IO.Path]::IsPathRooted($Spec)) {
    $Spec
} else { Join-Path $repoRoot $Spec }))
$comparison = if ([IO.Path]::DirectorySeparatorChar -eq '\') {
    [StringComparison]::OrdinalIgnoreCase
} else { [StringComparison]::Ordinal }
if (-not $specPath.StartsWith($institution + [IO.Path]::DirectorySeparatorChar, $comparison) -or
    $specPath -cnotmatch '\.spec\.ts$' -or -not (Test-Path -LiteralPath $specPath -PathType Leaf)) {
    throw 'Spec must be one existing .spec.ts file under frontend/tests/institution.'
}
for ($path = $specPath; $path -ne $repoRoot; $path = Split-Path -Parent $path) {
    if ((Get-Item -LiteralPath $path -Force).Attributes -band [IO.FileAttributes]::ReparsePoint) {
        throw 'Institution specs must not pass through a filesystem link.'
    }
}
$relativeSpec = $specPath.Substring($repoRoot.Length + 1).Replace('\', '/')
$head = [string](git -C $repoRoot rev-parse --verify HEAD)
if ($LASTEXITCODE -ne 0 -or $head -cnotmatch '^[a-f0-9]{40}$') { throw 'Cannot identify the current HEAD.' }
$blob = [string](git -C $repoRoot rev-parse --verify "${head}:$relativeSpec")
if ($LASTEXITCODE -ne 0 -or $blob -cnotmatch '^[a-f0-9]{40}$') {
    throw 'The spec must be present at the current HEAD.'
}
git -C $repoRoot diff --quiet $head -- $relativeSpec docker-compose.quality.yml infra/litellm
if ($LASTEXITCODE -ne 0) { throw 'The spec, Compose and mounted proxy inputs must match HEAD.' }
if (@(git -C $repoRoot ls-files --others -- infra/litellm).Count -or $LASTEXITCODE -ne 0) {
    throw 'Untracked proxy inputs would enter the institution runtime.'
}
$changes = @(git -C $repoRoot status --porcelain --untracked-files=normal)
if ($LASTEXITCODE -ne 0) { throw 'Cannot verify worktree status.' }

$images = [ordered]@{backend = $env:QUALITY_BACKEND_IMAGE; frontend = $env:QUALITY_FRONTEND_IMAGE}
foreach ($kind in $images.Keys) {
    $iid = $images[$kind]
    if ($iid -cnotmatch '^sha256:[a-f0-9]{64}$') {
        throw 'Set QUALITY_BACKEND_IMAGE and QUALITY_FRONTEND_IMAGE to immutable image IDs.'
    }
    $identity = [string](docker image inspect --format '{{.Id}}|{{index .Config.Labels "org.opencontainers.image.revision"}}' $iid)
    if ($LASTEXITCODE -ne 0 -or $identity -cne "$iid|$head") {
        throw "The $kind quality image must be local and labelled with the current HEAD."
    }
}

$project = 'df-quality-' + $head.Substring(0, 8) + '-spec-' + [guid]::NewGuid().ToString('N').Substring(0, 12)
$label = "label=com.docker.compose.project=$project"
function Assert-EmptyInstitutionProject {
    foreach ($kind in 'container', 'volume', 'network') {
        $arguments = @($kind, 'ls', '-q', '--filter', $label)
        if ($kind -eq 'container') { $arguments += '--all' }
        $existing = @(docker @arguments)
        if ($LASTEXITCODE -ne 0) { throw "Cannot inspect institution $kind resources." }
        if ($existing.Count) { throw "Institution project $project has existing $kind resources." }
    }
}

$output = Join-Path $repoRoot "tmp/quality-contract/$project"
if (-not (Test-QualityOutputBoundary $repoRoot $output)) {
    throw 'Institution output must stay under repository tmp without links.'
}
Assert-EmptyInstitutionProject
$owner = New-QualityOutput $output
$previousOutput = $env:QUALITY_CONTRACT_DIR
$explicitEnv = Join-Path $output 'isolated.env'
$compose = @('compose', '--env-file', $explicitEnv, '--project-directory', $repoRoot,
    '-p', $project, '-f', (Join-Path $repoRoot 'docker-compose.quality.yml'))
$runLog = Join-Path $output 'institution.log'
$browserLog = Join-Path $output 'browser.log'
$elapsed = [Diagnostics.Stopwatch]::StartNew()
$result = [ordered]@{head = $head; worktree_clean = $changes.Count -eq 0;
    spec = $relativeSpec; project = $project; images = $images;
    passed = 0; browser_exit = $null; cleanup_exit = $null; exit = 1}

function Invoke-InstitutionCompose([string]$Log, [string[]]$Arguments) {
    # Docker progress goes to stderr even for successful commands.
    $ErrorActionPreference = 'Continue'
    docker @compose @Arguments 2>&1 | Tee-Object -FilePath $Log -Append | Out-Host
    return $LASTEXITCODE
}

$started = $false
try {
    Set-Content -LiteralPath $explicitEnv -Value '# Isolated institution fixture' -Encoding ascii
    $env:QUALITY_CONTRACT_DIR = $output
    $started = $true
    $start = @('up', '-d', '--no-build', '--pull', 'never', '--wait', '--wait-timeout', '120', '--no-deps')
    $oneShot = @('run', '--rm', '--no-deps', '--pull', 'never')
    $stages = @(
        ($start + @('postgres-quality', 'redis-quality', 'minio-quality')),
        ($oneShot + 'institution-bootstrap-quality'),
        ($start + 'institution-upstream-quality'),
        ($start + 'institution-litellm-quality'),
        ($oneShot + 'institution-gateway-bootstrap-quality'),
        ($start + @('institution-api-quality', 'institution-dispatcher-quality',
            'institution-worker-default-quality', 'institution-worker-director-quality', 'institution-worker-heavy-quality'))
    )
    foreach ($stage in $stages) {
        $code = Invoke-InstitutionCompose $runLog $stage
        if ($code -ne 0) {
            $result.exit = $code
            throw "Institution startup failed (exit $code)."
        }
        if ($stage[-1] -eq 'minio-quality') {
            $network = [string](docker network inspect --format '{{.Internal}}|{{index .Labels "com.docker.compose.project"}}' "${project}_institution-quality")
            if ($LASTEXITCODE -ne 0 -or $network -cne "true|$project") {
                throw 'The owned institution network must be internal.'
            }
        }
    }

    # Playwright file arguments are regex filters. Match this one absolute container path.
    $filter = '^/workspace/' + [regex]::Escape($relativeSpec) + '$'
    $checkSpec = @'
node -e '
const source = require("node:fs").readFileSync(process.argv[1]);
const blob = require("node:crypto").createHash("sha1")
  .update(`blob ${source.length}\0`).update(source).digest("hex");
if (blob !== process.argv[2]) throw new Error("Institution spec in the image does not match HEAD");
' "$1" "$2"
exec npm run test:e2e -- --config playwright.institution.config.ts "$3"
'@
    $result.browser_exit = Invoke-InstitutionCompose $browserLog ($oneShot + @(
        'institution-browser-quality', 'sh', '-ec', $checkSpec, 'institution-smoke',
        "/workspace/$relativeSpec", $blob, $filter))
    $result.exit = $result.browser_exit
    $match = Select-String -LiteralPath $browserLog -Pattern '^\s*([1-9][0-9]*) passed\b' | Select-Object -Last 1
    if ($match) { $result.passed = [int]$match.Matches[0].Groups[1].Value }
    if ($result.exit -eq 0 -and $result.passed -eq 0) {
        $result.exit = 1
        throw 'Institution smoke did not report a passing test.'
    }
} catch {
    if ($result.exit -eq 0) { $result.exit = 1 }
    $result.error = $_.Exception.Message
    Write-Warning $result.error
} finally {
    try {
        if ($started) {
            if ($result.exit -ne 0) {
                try {
                    $null = Invoke-InstitutionCompose (Join-Path $output 'services.log') @('logs', '--no-color', '--tail', '100')
                } catch { Write-Warning 'Could not capture institution service logs.' }
            }
            $result.cleanup_exit = Invoke-InstitutionCompose $runLog @('down', '--volumes', '--remove-orphans')
            if ($result.cleanup_exit -ne 0 -and $result.exit -eq 0) { $result.exit = $result.cleanup_exit }
            Assert-EmptyInstitutionProject
        }
    } catch {
        if ($result.exit -eq 0) { $result.exit = 1 }
        $result.cleanup_error = $_.Exception.Message
        Write-Warning $result.cleanup_error
    } finally {
        $env:QUALITY_CONTRACT_DIR = $previousOutput
    }

    $result.elapsed_seconds = [Math]::Round($elapsed.Elapsed.TotalSeconds, 2)
    try {
        if (-not (Test-QualityOutputBoundary $repoRoot $output)) { throw 'Institution output boundary changed.' }
        $entries = @(Get-QualityOutputEntries $output)
        Assert-QualityOutputOwner $output $owner
        foreach ($file in $entries | Where-Object { -not $_.PSIsContainer }) {
            $relative = $file.FullName.Substring($output.Length + 1).Replace('\', '/')
            $discard = if ($result.exit -eq 0) {
                $relative.StartsWith('playwright-results/') -and (
                    $relative -match '/(?:\.playwright-artifacts-[^/]+/|trace\.zip$|test-(?:failed|finished)(?:-[0-9]+)?\.(?:png|jpe?g|webp)$)'
                )
            } else {
                $file.Name -notin @('.quality-owner', 'error-context.md') -and $file.Extension -ne '.log'
            }
            if ($discard -or $relative -ceq 'isolated.env') { Remove-Item -LiteralPath $file.FullName -Force }
        }
        foreach ($folder in $entries | Where-Object PSIsContainer | Sort-Object { $_.FullName.Length } -Descending) {
            if (-not (Get-ChildItem -LiteralPath $folder.FullName -Force | Select-Object -First 1)) {
                Remove-Item -LiteralPath $folder.FullName -Force
            }
        }
        $result | ConvertTo-Json -Depth 4 | Set-Content -LiteralPath (Join-Path $output 'summary.json') -Encoding utf8
    } catch {
        if ($result.exit -eq 0) { $result.exit = 1 }
        Write-Warning $_.Exception.Message
    }
    Write-Output "Institution smoke: $($result.passed) passed, $($result.elapsed_seconds)s, exit $($result.exit). $output"
}
exit $result.exit
