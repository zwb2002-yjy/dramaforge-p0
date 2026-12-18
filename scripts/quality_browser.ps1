# Browser groups may retry environmental failures once, without replaying other gates.
function Get-QualityAvailableMemory {
    if ([IO.Path]::DirectorySeparatorChar -eq '\') {
        $value = (Get-CimInstance -ClassName Win32_PerfFormattedData_PerfOS_Memory -ErrorAction Stop).AvailableMBytes
        if ($null -eq $value -or [string]$value -notmatch '^[0-9]+$') { throw 'Windows AvailableMBytes could not be read.' }
        return @{ available_mib = [long]$value; source = 'Windows AvailableMBytes' }
    }
    $line = Get-Content -LiteralPath '/proc/meminfo' -ErrorAction Stop | Where-Object { $_ -match '^MemAvailable:' } | Select-Object -First 1
    # Empty pipeline output does not refresh $Matches; never reuse an earlier capture.
    if ($null -eq $line -or $line -notmatch '^MemAvailable:\s+([0-9]+)\s+kB$') { throw 'Linux MemAvailable could not be read.' }
    return @{ available_mib = [long][Math]::Floor([long]$Matches[1] / 1024); source = 'Linux MemAvailable' }
}

function Test-QualityBrowserMemory([Collections.IDictionary]$Probe, [string]$Phase) {
    try { $reading = Get-QualityAvailableMemory }
    catch {
        $Probe.memory_checks += @{ phase = $Phase; error = $_.Exception.Message }
        $Probe.reasons += 'memory_probe_failed'
        return $false
    }
    $Probe.memory_checks += @{ phase = $Phase; available_mib = $reading.available_mib; source = $reading.source; minimum_mib = 2048 }
    Write-Host "Browser memory $Phase $($reading.available_mib) MiB ($($reading.source)); minimum 2048 MiB."
    if ($reading.available_mib -ge 2048) { return $true }
    $Probe.reasons += 'memory_below_minimum'
    return $false
}

function Invoke-QualityBrowserCompose([string[]]$Compose, [string[]]$Arguments, [string]$Log) {
    $ErrorActionPreference = 'Continue'
    docker @Compose @Arguments 2>&1 | Tee-Object -FilePath $Log -Append | Out-Host
    return $LASTEXITCODE
}

function Get-QualityBrowserFailureSignals([string]$Output) {
    $prefix = '^\s*(?:[a-z0-9_.-]+\s*\|\s*)?'
    $memoryMessages = @(
        '(?:(?:Error|SystemError|OSError):\s*(?:(?:apiRequestContext|browserContext)\.[a-z0-9_]+:\s*)?)?ENOMEM:\s*(?:not enough memory|cannot allocate memory|out of memory)\b',
        '(?:Error:\s*)?spawn(?:\s+\S+)?\s+ENOMEM\s*$',
        'npm\s+(?:error|ERR!)\s+code\s+ENOMEM\s*$',
        'FATAL ERROR:.*\bJavaScript heap out of memory\b'
    )
    $memoryError = $prefix + '(?:' + ($memoryMessages -join '|') + ')'
    $traceError = $prefix + '(?:Error:\s*|Error (?:reading|loading)\s+|Playwright trace error:\s*)' +
        '(?:Playwright trace|\S*\btrace\.zip)(?:\s+is truncated|\s*:\s*' +
        '(?:end of central directory|unexpected end of (?:file|data|archive)|(?:file|archive) is truncated))\b'
    $files = @(Get-QualityOutputEntries $Output | Where-Object { -not $_.PSIsContainer })
    foreach ($file in $files) {
        if ($file.Extension -eq '.log' -and $file.Name -in @('browser.log', 'startup.log', 'services.log')) {
            if (Select-String -LiteralPath $file.FullName -ErrorAction Stop -Quiet -Pattern $memoryError) { 'memory_error_log' }
            if (Select-String -LiteralPath $file.FullName -ErrorAction Stop -Quiet -Pattern $traceError) { 'trace_truncated_log' }
        }
        if ($file.Name -ceq 'trace.zip') {
            if (-not ('IO.Compression.ZipFile' -as [type])) { Add-Type -AssemblyName System.IO.Compression.FileSystem }
            try {
                $zip = [IO.Compression.ZipFile]::OpenRead($file.FullName)
                try {
                    $buffer = [byte[]]::new(65536)
                    foreach ($entry in $zip.Entries) {
                        $length = 0L
                        $stream = $entry.Open()
                        try {
                            while (($read = $stream.Read($buffer, 0, $buffer.Length)) -gt 0) { $length += $read }
                        } finally { $stream.Dispose() }
                        if ($length -ne $entry.Length) { throw [IO.InvalidDataException]::new('Trace ZIP entry length differs.') }
                    }
                } finally { $zip.Dispose() }
            } catch [IO.InvalidDataException], [IO.EndOfStreamException] { 'trace_zip_invalid' }
        }
    }
}

function Start-QualityInstitution([string[]]$Compose, [string]$Project, [string]$Log, [Collections.IDictionary]$Stages) {
    $up = @('up', '-d', '--no-build', '--pull', 'never', '--wait', '--wait-timeout', '120', '--no-deps')
    $once = @('run', '--rm', '--no-deps', '--pull', 'never')
    $commands = [ordered]@{
        stateful = $up + @('postgres-quality', 'redis-quality', 'minio-quality')
        bootstrap = $once + 'institution-bootstrap-quality'
        upstream = $up + 'institution-upstream-quality'
        proxy = $up + 'institution-litellm-quality'
        gateway = $once + 'institution-gateway-bootstrap-quality'
        institution_start = $up + @('institution-api-quality', 'institution-worker-quality')
    }
    foreach ($name in $commands.Keys) {
        $Stages[$name] = Invoke-QualityBrowserCompose $Compose $commands[$name] $Log
        if ($Stages[$name] -ne 0) { return $Stages[$name] }
        if ($name -eq 'stateful') {
            $Stages.institution_internal_network = 1
            Assert-InternalInstitutionNetwork $Project
            $Stages.institution_internal_network = 0
        }
    }
    $probe = @'
import json
from os import environ
import psycopg

url = environ["DATABASE_URL"].replace("postgresql+asyncpg://", "postgresql://", 1)
with psycopg.connect(url) as db:
    row = db.execute("""SELECT current_user, current_database(), rolsuper OR rolcreatedb OR rolcreaterole,
                         pg_has_role(current_user, datdba, 'MEMBER'),
                         has_database_privilege(current_user, 'litellm_institution', 'CONNECT')
                         FROM pg_roles, pg_database
                         WHERE rolname = current_user AND datname = current_database()""").fetchone()
    if row != ("dramaforge_app", "dramaforge_institution", False, True, False):
        raise RuntimeError("Institution fixture database ownership differs")
checks = {"role": row[0], "database": row[1], "cluster_admin": row[2], "database_owner": row[3],
          "proxy_access": row[4]}
print(json.dumps(checks))
'@
    $Stages.institution_db_role = Invoke-QualityBrowserCompose $Compose @('exec', '-T', 'institution-api-quality',
        '/workspace/backend/.venv/bin/python', '-c', $probe) $Log
    return $Stages.institution_db_role
}

function Invoke-QualityBrowserAttempt([string]$Kind, [string]$Project, [string]$SourceRoot,
    [string]$OutputRoot, [int]$Number, [string[]]$Command, [Collections.IDictionary]$Probe) {
    $institution = $Kind -eq 'institution'
    $scope = if ($institution) { "$Project-institution-$Number" } else { $Project }
    $name = "$scope-$Kind-browser-$Number"
    $folder = "$Kind-attempt-$Number"
    $output = Join-Path $OutputRoot "playwright-results/$folder"
    if (Test-Path -LiteralPath $output) { throw 'Browser attempt output already exists.' }
    New-Item -ItemType Directory -Path $output | Out-Null
    $attempt = [ordered]@{ number = $Number; project = $scope; output = $folder; stages = [ordered]@{};
        image_ids = @{ backend = $env:QUALITY_BACKEND_IMAGE; frontend = $env:QUALITY_FRONTEND_IMAGE;
            proxy = $env:QUALITY_PROXY_IMAGE };
        browser_started = $false; browser_exit = $null; browser_last_line = $null; passed = 0; container = $null;
        cleanup_exit = $null; outcome = 'execution_failed'; exit = 1 }
    $priorOutput = $env:QUALITY_CONTRACT_DIR
    $owned = $false
    $browserOwned = $false
    $compose = @('compose', '--env-file', (Join-Path $output 'isolated.env'), '--project-directory', $SourceRoot,
        '-p', $scope, '-f', (Join-Path $SourceRoot 'docker-compose.quality.yml'))
    $startupLog = Join-Path $output 'startup.log'
    $browserLog = Join-Path $output 'browser.log'
    $started = Test-QualityBrowserMemory $Probe $(if ($institution) { 'before_institution' } else { 'before_browser' })
    try {
        if ($started) {
            Set-Content -LiteralPath (Join-Path $output 'isolated.env') -Value '# Isolated browser attempt' -Encoding ascii
            Assert-EmptyQualityProject $scope
            $owned = $true
            if ($institution) {
                if ($env:GITHUB_OUTPUT) {
                    Add-Content -LiteralPath $env:GITHUB_OUTPUT -Value "institution_project_$Number=$scope" -Encoding utf8
                }
            } else {
                Copy-Item -LiteralPath (Join-Path $OutputRoot 'openapi.json') -Destination $output
            }
            $env:QUALITY_CONTRACT_DIR = $output
            if ($institution) { $attempt.exit = Start-QualityInstitution $compose $scope $startupLog $attempt.stages }
            if (-not $institution -or $attempt.exit -eq 0) {
                # The healthy services consume memory. Re-sample the host at admission.
                if (-not $institution -or (Test-QualityBrowserMemory $Probe 'before_browser')) {
                    $existing = @(docker container ls --all --quiet --filter "name=^/${name}$")
                    if ($LASTEXITCODE -ne 0 -or $existing.Count) { throw 'Browser container name is unavailable.' }
                    # Do not let Compose create this bind root as root:0755.
                    $browserOutput = Join-Path $output 'playwright-results'
                    New-Item -ItemType Directory -Path $browserOutput | Out-Null
                    if ($institution -and $IsLinux) {
                        # Inherit the caller's group on every nested path. The
                        # institution entrypoint permits that group to clean up.
                        chmod g+s -- $browserOutput
                        if ($LASTEXITCODE -ne 0) { throw 'Cannot set group inheritance on institution browser output.' }
                    }
                    $attempt.browser_started = $true
                    $service = if ($institution) { 'institution-browser-quality' } else { 'frontend-quality' }
                    $attempt.browser_exit = Invoke-QualityBrowserCompose $compose (@('run', '--no-deps', '--pull', 'never', '--name', $name, $service) + $Command) $browserLog
                    $attempt.exit = $attempt.browser_exit
                    Get-Content -LiteralPath $browserLog -ErrorAction Stop | ForEach-Object {
                        if ($_.Trim()) { $attempt.browser_last_line = $_ }
                        if ($_ -match '^\s*([1-9][0-9]*) passed(?:\s+\([^()]+\))?\s*$') {
                            $attempt.passed = [int]$Matches[1]
                        }
                    }
                    $state = [string](docker container inspect --format '{{index .Config.Labels "com.docker.compose.project"}}|{{json .State}}' $name 2>$null)
                    if ($LASTEXITCODE -eq 0 -and $state.StartsWith("$scope|")) {
                        $browserOwned = $true
                        $details = $state.Substring($scope.Length + 1) | ConvertFrom-Json
                        $attempt.container = @{ oom_killed = [bool]$details.OOMKilled; exit = $details.ExitCode; status = $details.Status }
                        if ($details.OOMKilled -eq $true) { $Probe.reasons += 'container_oom_killed' }
                    } else {
                        $unverified = @(docker container ls --all --quiet --filter "name=^/${name}$")
                        if ($LASTEXITCODE -ne 0 -or $unverified.Count) {
                            $attempt.cleanup_error = 'Cannot verify the browser container ownership.'
                        }
                        if ($attempt.exit -eq 0) { throw 'Cannot verify the browser container state.' }
                    }
                    if ($attempt.exit -eq 0) {
                        if ($attempt.passed -eq 0) { throw 'Browser did not report a passing test.' }
                        $attempt.outcome = 'passed'
                    }
                    elseif ($attempt.container -and $attempt.container.status -eq 'exited') { $attempt.outcome = 'product_failed' }
                } else { $attempt.exit = 1 }
            }
        }
    } catch {
        if ($attempt.exit -eq 0) { $attempt.exit = 1 }
        $attempt.error = $_.Exception.Message
    } finally {
        try {
            if ($owned -and $attempt.exit -ne 0) {
                $serviceIds = @(docker container ls --all --quiet --filter "label=com.docker.compose.project=$scope")
                if ($LASTEXITCODE -eq 0 -and $serviceIds.Count) {
                    $states = @(docker inspect --format '{{.Name}}|{{.State.OOMKilled}}' @serviceIds)
                    if ($LASTEXITCODE -eq 0) {
                        $Probe.oom_services = @($states | Where-Object { $_ -match '\|true$' } | ForEach-Object { ($_ -split '\|', 2)[0] })
                        if ($Probe.oom_services.Count) { $Probe.reasons += 'service_oom_killed' }
                    }
                }
                try { $null = Invoke-QualityBrowserCompose $compose @('logs', '--no-color', '--tail', '100') (Join-Path $output 'services.log') }
                catch { Write-Warning 'Cannot collect browser service diagnostics.' }
            }
            $Probe.reasons += @(Get-QualityBrowserFailureSignals $output)
        } catch {
            $attempt.diagnostics_error = $_.Exception.Message
        } finally {
            try {
                if ($browserOwned) {
                    docker container rm --force $name | Out-Host
                    if ($LASTEXITCODE -ne 0) { throw 'Cannot remove the owned browser container.' }
                    $remaining = @(docker container ls --all --quiet --filter "name=^/${name}$")
                    if ($LASTEXITCODE -ne 0 -or $remaining.Count) { throw 'Browser container cleanup was not verified.' }
                }
            } catch { $attempt.cleanup_error = $_.Exception.Message }
            try {
                if ($owned) {
                    $attempt.cleanup_exit = Invoke-QualityBrowserCompose $compose @('down', '--volumes', '--remove-orphans') (Join-Path $output 'cleanup.log')
                    $attempt.remaining_resources = Get-QualityProjectResourceCounts $scope
                    if ($attempt.cleanup_exit -ne 0 -or @($attempt.remaining_resources.Values | Where-Object { $_ -gt 0 }).Count) {
                        throw 'Browser scope cleanup failed.'
                    }
                }
            } catch { $attempt.cleanup_error = $_.Exception.Message }
            finally { $env:QUALITY_CONTRACT_DIR = $priorOutput }
        }
    }
    if ($attempt.diagnostics_error) {
        $attempt.outcome = 'diagnostics_failed'
        if ($attempt.exit -eq 0) { $attempt.exit = 1 }
    } elseif ($Probe.reasons.Count) {
        $Probe.reasons = @($Probe.reasons | Select-Object -Unique)
        $attempt.outcome = 'inconclusive'
        if ($attempt.exit -eq 0) { $attempt.exit = 1 }
    }
    return $attempt
}

function Invoke-QualityBrowserGroup([string]$Kind, [string]$Project, [string]$SourceRoot,
    [string]$OutputRoot, [string]$CallerRoot, [string]$CallerHead, [string[]]$Command = @()) {
    $group = [ordered]@{ outcome = 'inconclusive'; exit = 75; attempts = @(); environment_probes = @() }
    $images = @{ backend = $env:QUALITY_BACKEND_IMAGE; frontend = $env:QUALITY_FRONTEND_IMAGE;
        proxy = $env:QUALITY_PROXY_IMAGE }
    foreach ($number in 1, 2) {
        if ($number -eq 2) {
            Write-Host 'Waiting 60 seconds for browser resources before the environmental retry.'
            Start-Sleep -Seconds 60
            $caller = @{ head = $CallerHead }
            try { Assert-QualityCallerUnchanged $CallerRoot $caller }
            catch {
                $group.outcome = 'caller_changed'
                $group.exit = 1
                $group.caller_state_error = $_.Exception.Message
                $group.retry_caller = $caller
                break
            }
        }
        if ($env:QUALITY_BACKEND_IMAGE -cne $images.backend -or $env:QUALITY_FRONTEND_IMAGE -cne $images.frontend -or
            $env:QUALITY_PROXY_IMAGE -cne $images.proxy) {
            $group.outcome = 'image_identity_changed'
            $group.exit = 1
            $group.image_state_error = 'Frozen browser image IDs changed before retry.'
            $group.image_ids = $images
            break
        }
        $probe = [ordered]@{ attempt = $number; memory_checks = @(); reasons = @() }
        $last = Invoke-QualityBrowserAttempt $Kind $Project $SourceRoot $OutputRoot $number $Command $probe
        $group.attempts += $last
        $group.environment_probes += $probe
        if ($last.cleanup_error) {
            $group.outcome = 'cleanup_failed'
            $group.exit = 1
            break
        }
        if ($last.outcome -ne 'inconclusive') {
            $group.outcome = $last.outcome
            $group.exit = if ($last.exit -eq 75) { 1 } else { $last.exit }
            break
        }
        if ($number -eq 1 -and $env:GITHUB_OUTPUT) {
            Add-Content -LiteralPath $env:GITHUB_OUTPUT -Value 'browser_environment_retry=true' -Encoding utf8
        }
    }
    return $group
}

function Get-QualityCheckResult([int]$Exit) {
    $outcome = if ($Exit -eq 0) { 'passed' } else { 'failed' }
    return @{ outcome = $outcome; exit = $Exit }
}

function Get-QualityBrowserProductCheck([Collections.IDictionary]$Group) {
    $last = $Group.attempts[-1]
    if ($last.outcome -in @('passed', 'product_failed')) { return Get-QualityCheckResult $last.browser_exit }
    if ($last.outcome -eq 'inconclusive') { return @{ outcome = 'inconclusive'; exit = $null } }
    $outcome = if ($last.browser_started) { 'not_completed' } else { 'not_run' }
    return @{ outcome = $outcome; exit = $null }
}

function Get-QualityInstitutionProductChecks([Collections.IDictionary]$Group) {
    $checks = [ordered]@{}
    $attempts = @($Group.attempts)
    foreach ($name in 'institution_internal_network', 'institution_db_role') {
        # A retry can stop before the attempt ahead of it, so each stage is read
        # from the latest attempt that actually recorded it.
        $checks[$name] = @{ outcome = 'not_run'; exit = $null }
        for ($index = $attempts.Count - 1; $index -ge 0; $index--) {
            $attempt = $attempts[$index]
            if (-not $attempt.stages -or -not $attempt.stages.Contains($name)) { continue }
            if ($attempt.outcome -eq 'inconclusive' -and $attempt.stages[$name] -ne 0) {
                $checks[$name] = @{ outcome = 'inconclusive'; exit = $null }
            } else {
                $checks[$name] = Get-QualityCheckResult $attempt.stages[$name]
            }
            break
        }
    }
    $checks.institution_browser = Get-QualityBrowserProductCheck $Group
    return $checks
}
