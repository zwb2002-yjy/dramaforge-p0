param([Parameter(Mandatory)][string]$RunSummary)

# Synthetic fixture only. Verify one passing browser run's actual downloads,
# without a network, using the backend image of its recorded immutable source.
$ErrorActionPreference = 'Stop'
$PSNativeCommandUseErrorActionPreference = $false
$repoRoot = [IO.Path]::GetFullPath((Split-Path -Parent $PSScriptRoot))
. (Join-Path $PSScriptRoot 'quality_output.ps1')
$summary = (Resolve-Path -LiteralPath $RunSummary).ProviderPath
$output = Split-Path -Parent $summary
if ((Split-Path -Leaf $summary) -cne 'summary.json' -or
    -not (Test-QualityOutputBoundary $repoRoot $output) -or
    ((Get-Item -LiteralPath $summary).Attributes -band [IO.FileAttributes]::ReparsePoint)) {
    throw 'Expected a source-bound quality summary under repository tmp.'
}
$state = Get-Content -Raw -LiteralPath $summary -Encoding utf8 | ConvertFrom-Json
$head = [string](git -C $repoRoot rev-parse HEAD)
if ($LASTEXITCODE -ne 0 -or $state.head -cne $head -or $state.end_head -cne $head -or
    $state.spec -cne 'frontend/tests/institution/complete-film-narration.spec.ts' -or
    $state.exit -ne 0 -or $state.browser_exit -ne 0 -or $state.cleanup_exit -ne 0 -or
    $state.worktree_clean -ne $true -or $state.end_worktree_clean -ne $true) {
    throw 'Expected a passing institution narration browser run of the selected source.'
}
$attempts = @($state.attempts | Where-Object { $_.outcome -eq 'passed' -and $_.cleanup_exit -eq 0 })
if ($attempts.Count -ne 1 -or $attempts[0].output -cnotmatch '^institution-attempt-[1-9][0-9]*$') {
    throw 'Could not identify exactly one passing institution attempt.'
}
$attemptDir = Join-Path $output ("playwright-results/{0}/playwright-results" -f $attempts[0].output)
if (-not (Test-QualityOutputBoundary $repoRoot $attemptDir)) {
    throw 'Expected isolated browser artifacts from the passing case.'
}
$entries = @(Get-QualityOutputEntries $attemptDir)
$files = @($entries | Where-Object { -not $_.PSIsContainer -and $_.Name -ceq 'synthetic-narration-delivery.json' })
if ($files.Count -ne 1) { throw 'Expected one verified browser delivery receipt.' }
$artifactDir = $files[0].Directory.FullName
foreach ($name in @('episode-1.mp4', 'episode-1.srt')) {
    $artifact = Get-Item -LiteralPath (Join-Path $artifactDir $name)
    if ($artifact.PSIsContainer -or ($artifact.Attributes -band [IO.FileAttributes]::ReparsePoint)) {
        throw "Expected the case's direct download: $name"
    }
}
$backend = [string]$state.images.backend
if ($backend -cnotmatch '^sha256:[a-f0-9]{64}$') { throw 'Missing immutable backend quality image id.' }
$identity = [string](docker image inspect --format '{{.Id}}|{{index .Config.Labels "org.opencontainers.image.revision"}}' $backend)
if ($LASTEXITCODE -ne 0 -or $identity -cne "$backend|$head") {
    throw 'Quality backend must be the immutable browser source build.'
}
$command = @('run', '--rm', '--pull', 'never', '--network', 'none', '--read-only', '--cap-drop',
    'ALL', '--pids-limit', '64', '--security-opt', 'no-new-privileges', '--tmpfs', '/tmp',
    '--memory', '256m', '--mount', "type=bind,source=$artifactDir,target=/artifact,readonly",
    '--workdir', '/workspace/backend', '--entrypoint', '/workspace/backend/.venv/bin/python',
    $backend, 'tests/fixtures/institution_narration.py', '/artifact/episode-1.mp4',
    '/artifact/episode-1.srt', '--manifest', '/artifact/synthetic-narration-delivery.json')
& docker @command
exit $LASTEXITCODE
