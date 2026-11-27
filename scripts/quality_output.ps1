# Shared gate checks for Git input and owned verification output.
function Get-QualityCallerState([string]$RepoRoot) {
    $head = [string](git -C $RepoRoot rev-parse --verify HEAD)
    if ($LASTEXITCODE -ne 0 -or $head -cnotmatch '^[a-f0-9]{40}$') { throw 'Cannot identify caller HEAD.' }
    $changes = @(git -C $RepoRoot status --porcelain --untracked-files=normal)
    if ($LASTEXITCODE -ne 0) { throw 'Cannot verify caller worktree status.' }
    return @{ head = $head; worktree_clean = $changes.Count -eq 0 }
}

function Assert-QualityCallerUnchanged([string]$RepoRoot, [Collections.IDictionary]$Summary) {
    $state = Get-QualityCallerState $RepoRoot
    $Summary.end_head = $state.head
    $Summary.end_worktree_clean = $state.worktree_clean
    if ($state.head -cne $Summary.head -or -not $state.worktree_clean) {
        throw 'Caller HEAD or worktree status changed during verification.'
    }
}

function Test-QualityOutputBoundary([string]$RepoRoot, [string]$Path) {
    $temporaryRoot = [IO.Path]::GetFullPath((Join-Path $RepoRoot 'tmp')).TrimEnd('\', '/')
    $candidate = [IO.Path]::GetFullPath($Path).TrimEnd('\', '/')
    $comparison = if ([IO.Path]::DirectorySeparatorChar -eq '\') {
        [StringComparison]::OrdinalIgnoreCase
    } else { [StringComparison]::Ordinal }
    if (-not $candidate.StartsWith($temporaryRoot + [IO.Path]::DirectorySeparatorChar, $comparison)) {
        return $false
    }
    $ancestor = $candidate
    while ($ancestor) {
        if ((Test-Path -LiteralPath $ancestor) -and
            ((Get-Item -LiteralPath $ancestor -Force).Attributes -band [IO.FileAttributes]::ReparsePoint)) {
            return $false
        }
        $ancestor = Split-Path -Parent $ancestor
    }
    return $true
}

function New-QualityOutput([string]$Path) {
    if ((Test-Path -LiteralPath $Path) -and @(Get-ChildItem -LiteralPath $Path -Force).Count -gt 0) {
        throw 'Quality output directory is not empty; preserve it and select a fresh directory.'
    }
    New-Item -ItemType Directory -Force -Path $Path | Out-Null
    $owner = [guid]::NewGuid().ToString('N')
    New-Item -ItemType File -Path (Join-Path $Path '.quality-owner') -Value $owner | Out-Null
    return $owner
}

function Get-QualityOutputEntries([string]$Path) {
    $pending = [Collections.Generic.Stack[string]]::new()
    $pending.Push([IO.Path]::GetFullPath($Path))
    while ($pending.Count -gt 0) {
        foreach ($entry in Get-ChildItem -LiteralPath $pending.Pop() -Force) {
            if ($entry.Attributes -band [IO.FileAttributes]::ReparsePoint) {
                throw "Quality output contains a link; retained: $Path"
            }
            if ($entry.PSIsContainer) { $pending.Push($entry.FullName) }
            $entry
        }
    }
}

function Assert-QualityOutputOwner([string]$Path, [string]$Owner) {
    $marker = Join-Path $Path '.quality-owner'
    if (-not (Test-Path -LiteralPath $marker -PathType Leaf) -or
        ((Get-Item -LiteralPath $marker -Force).Attributes -band [IO.FileAttributes]::ReparsePoint) -or
        (Get-Content -LiteralPath $marker -Raw) -cne $Owner) {
        throw "Quality output ownership changed; retained: $Path"
    }
}

function Clear-QualityOutput([string]$RepoRoot, [string]$Path, [string]$Owner, [string[]]$KeepRootFiles = @()) {
    if (-not (Test-QualityOutputBoundary $RepoRoot $Path)) {
        Write-Warning "Outputs retained outside the safe repository tmp boundary: $Path"
        return
    }
    Get-QualityOutputEntries $Path | Out-Null
    Assert-QualityOutputOwner $Path $Owner
    if ($KeepRootFiles.Count) {
        foreach ($entry in Get-ChildItem -LiteralPath $Path -Force) {
            if ($entry.PSIsContainer -or $entry.Name -cnotin ($KeepRootFiles + '.quality-owner')) {
                Remove-Item -LiteralPath $entry.FullName -Recurse -Force
            }
        }
        return
    }
    Remove-Item -LiteralPath ([IO.Path]::GetFullPath($Path)) -Recurse -Force
    Write-Output 'Quality checks passed; temporary outputs removed.'
}

function Get-QualityProjectResourceCounts([string]$Project) {
    $counts = [ordered]@{}
    foreach ($kind in 'container', 'volume', 'network') {
        $arguments = @($kind, 'ls', '-q', '--filter', "label=com.docker.compose.project=$Project")
        if ($kind -eq 'container') { $arguments += '--all' }
        $existing = @(docker @arguments)
        if ($LASTEXITCODE -ne 0) { throw "Cannot inspect quality $kind resources." }
        $counts[$kind] = $existing.Count
    }
    return $counts
}

function Assert-EmptyQualityProject([string]$Project) {
    $counts = Get-QualityProjectResourceCounts $Project
    foreach ($kind in $counts.Keys) {
        if ($counts[$kind]) { throw "Quality project $Project already has $kind resources." }
    }
}

function Assert-InternalInstitutionNetwork([string]$Project) {
    $network = [string](docker network inspect --format '{{.Internal}}|{{index .Labels "com.docker.compose.project"}}' "${Project}_institution-quality")
    if ($LASTEXITCODE -ne 0 -or $network -cne "true|$Project") {
        throw 'The owned institution network must be internal.'
    }
}
