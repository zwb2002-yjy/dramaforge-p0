param([Parameter(Mandatory)][string]$Spec)

$ErrorActionPreference = 'Stop'
$PSNativeCommandUseErrorActionPreference = $false
$repoRoot = [IO.Path]::GetFullPath((Split-Path -Parent $PSScriptRoot))
. (Join-Path $PSScriptRoot 'quality_output.ps1')
. (Join-Path $PSScriptRoot 'quality_browser.ps1')
$caller = Get-QualityCallerState $repoRoot
if (-not $caller.worktree_clean) { throw 'Institution smoke requires a clean worktree (git status --porcelain is not empty).' }
$head = $caller.head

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
$blob = [string](git -C $repoRoot rev-parse --verify "${head}:$relativeSpec")
if ($LASTEXITCODE -ne 0 -or $blob -cnotmatch '^[a-f0-9]{40}$') {
    throw 'The spec must be present at the current HEAD.'
}
git -C $repoRoot diff --quiet $head -- $relativeSpec docker-compose.quality.yml infra/litellm
if ($LASTEXITCODE -ne 0) { throw 'The spec, Compose and mounted proxy inputs must match HEAD.' }
if (@(git -C $repoRoot ls-files --others -- infra/litellm).Count -or $LASTEXITCODE -ne 0) {
    throw 'Untracked proxy inputs would enter the institution runtime.'
}
$images = [ordered]@{backend = $env:QUALITY_BACKEND_IMAGE; frontend = $env:QUALITY_FRONTEND_IMAGE;
    proxy = $env:QUALITY_PROXY_IMAGE}
foreach ($kind in $images.Keys) {
    $iid = $images[$kind]
    if ($iid -cnotmatch '^sha256:[a-f0-9]{64}$') {
        throw 'Set QUALITY_BACKEND_IMAGE, QUALITY_FRONTEND_IMAGE and QUALITY_PROXY_IMAGE to immutable image IDs.'
    }
    $identity = [string](docker image inspect --format '{{.Id}}|{{index .Config.Labels "org.opencontainers.image.revision"}}' $iid)
    if ($LASTEXITCODE -ne 0 -or $identity -cne "$iid|$head") {
        throw "The $kind quality image must be local and labelled with the current HEAD."
    }
}

$project = 'df-quality-' + $head.Substring(0, 8) + '-spec-' + [guid]::NewGuid().ToString('N').Substring(0, 12)

$output = Join-Path $repoRoot "tmp/quality-contract/$project"
if (-not (Test-QualityOutputBoundary $repoRoot $output)) {
    throw 'Institution output must stay under repository tmp without links.'
}
Assert-EmptyQualityProject $project
$owner = New-QualityOutput $output
$elapsed = [Diagnostics.Stopwatch]::StartNew()
$result = [ordered]@{head = $head; worktree_clean = $caller.worktree_clean;
    end_head = $null; end_worktree_clean = $null;
    spec = $relativeSpec; project = $project; images = $images;
    product_checks = Get-QualityInstitutionProductChecks @{ attempts = @() }; environment_probes = @();
    passed = 0; browser_exit = $null; cleanup_exit = $null; outcome = 'execution_failed'; attempts = @(); exit = 1}

try {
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
    $checkSpec = $checkSpec.Replace("`r`n", "`n")
    $group = Invoke-QualityBrowserGroup 'institution' $project $repoRoot $output $repoRoot $head @(
        'sh', '-ec', $checkSpec, 'institution-smoke', "/workspace/$relativeSpec", $blob, $filter)
    $result.attempts = $group.attempts
    $result.product_checks = Get-QualityInstitutionProductChecks $group
    $result.environment_probes = $group.environment_probes
    $result.outcome = $group.outcome
    $result.exit = $group.exit
    if ($group.caller_state_error) { $result.retry_caller_state_error = $group.caller_state_error }
    if ($group.image_state_error) { $result.retry_image_state_error = $group.image_state_error }
    $last = $group.attempts[-1]
    $result.browser_exit = $last.browser_exit
    # A retry can stop before it owns anything; keep the last cleanup that ran.
    foreach ($attempt in @($group.attempts)) {
        if ($null -ne $attempt.cleanup_exit) { $result.cleanup_exit = $attempt.cleanup_exit }
    }
    if ($group.outcome -eq 'passed') { $result.passed = $last.passed }
    if ($result.exit -eq 0 -and @($result.product_checks.Values | Where-Object { $_.outcome -ne 'passed' }).Count) {
        throw 'Institution smoke did not complete all product checks.'
    }
} catch {
    if ($result.exit -in @(0, 75)) { $result.outcome = 'execution_failed'; $result.exit = 1 }
    $result.error = $_.Exception.Message
    Write-Warning $result.error
} finally {
    try { Assert-QualityCallerUnchanged $repoRoot $result }
    catch {
        if ($result.exit -in @(0, 75)) { $result.outcome = 'caller_changed'; $result.exit = 1 }
        $result.caller_state_error = $_.Exception.Message
        Write-Warning $result.caller_state_error
    }

    $result.elapsed_seconds = [Math]::Round($elapsed.Elapsed.TotalSeconds, 2)
    try {
        if (-not (Test-QualityOutputBoundary $repoRoot $output)) { throw 'Institution output boundary changed.' }
        $entries = @(Get-QualityOutputEntries $output)
        Assert-QualityOutputOwner $output $owner
        foreach ($file in $entries | Where-Object { -not $_.PSIsContainer }) {
            $relative = $file.FullName.Substring($output.Length + 1).Replace('\', '/')
            $failedAttempt = $result.attempts | Where-Object { $_.outcome -ne 'passed' -and $relative.StartsWith("playwright-results/$($_.output)/") }
            $discard = if ($result.exit -eq 0 -and -not $failedAttempt) {
                $relative.StartsWith('playwright-results/') -and (
                    $relative -match '/(?:\.playwright-artifacts-[^/]+/|trace\.zip$|test-(?:failed|finished)(?:-[0-9]+)?\.(?:png|jpe?g|webp)$)'
                )
            } else {
                $file.Name -notin @('.quality-owner', 'error-context.md') -and $file.Extension -ne '.log'
            }
            if ($discard -or $file.Name -ceq 'isolated.env') { Remove-Item -LiteralPath $file.FullName -Force }
        }
        foreach ($folder in $entries | Where-Object PSIsContainer | Sort-Object { $_.FullName.Length } -Descending) {
            if (-not (Get-ChildItem -LiteralPath $folder.FullName -Force | Select-Object -First 1)) {
                Remove-Item -LiteralPath $folder.FullName -Force
            }
        }
        $result | ConvertTo-Json -Depth 10 | Set-Content -LiteralPath (Join-Path $output 'summary.json') -Encoding utf8
    } catch {
        if ($result.exit -in @(0, 75)) { $result.outcome = 'output_failed'; $result.exit = 1 }
        Write-Warning $_.Exception.Message
    }
    Write-Output "Institution smoke: $($result.outcome), $($result.passed) passed, $($result.elapsed_seconds)s, exit $($result.exit). $output"
}
exit $result.exit
