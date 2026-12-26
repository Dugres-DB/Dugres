# SPDX-License-Identifier: MIT
#requires -Version 5.1
# Real PowerShell orchestration tests with mocked Docker command responses.
# This is not a Docker image, Docker Desktop or clean Windows acceptance test.
param([string]$ReportDirectory = '')

$ErrorActionPreference = 'Stop'
. (Join-Path (Split-Path -Parent $PSScriptRoot) 'tools/windows-start.ps1')
$temporary = Join-Path ([System.IO.Path]::GetTempPath()) ('dugres-startup-test-' + [guid]::NewGuid().ToString('N'))
$script:Fixture = Join-Path $temporary 'source path with spaces'
New-Item -Path $script:Fixture -ItemType Directory -Force | Out-Null
$script:Calls = New-Object System.Collections.ArrayList
$script:FailureCommand = ''
$script:ResolvedImage = 'dugres/db:development'
$script:UnsupportedWait = $false
$script:MalformedConfiguration = $false
$script:NativeDiagnostic = $null
$originalImage = [Environment]::GetEnvironmentVariable('DUGRES_IMAGE', 'Process')
$originalLocation = (Get-Location).Path
$results = New-Object System.Collections.ArrayList
$report = @{ status = 'failed'; scope = 'PowerShell helper command flows with mocked Docker responses; not product image, Windows Desktop or registry acceptance';
    runtime = $PSVersionTable.PSVersion.ToString(); platform = [Environment]::OSVersion.VersionString; cases = $results;
    windows_batch_wrapper_verified = $false; windows_powershell_5_1_verified = $false }

function Assert-Startup {
    param([bool]$Condition, [string]$Message)
    if (-not $Condition) { throw $Message }
}

function global:docker {
    $command = $args -join ' '
    $null = $script:Calls.Add($command)
    $global:LASTEXITCODE = 0
    if ($null -ne $script:NativeDiagnostic) {
        $runtime = (Get-Process -Id $PID).Path
        & $runtime -NoLogo -NoProfile -Command ('[Console]::Error.WriteLine("synthetic native progress"); exit ' + $script:NativeDiagnostic)
        $global:LASTEXITCODE = $LASTEXITCODE
        return
    }
    if ($command -eq $script:FailureCommand) { $global:LASTEXITCODE = 19; return }
    if ($command -eq 'compose up --help') {
        if ($script:UnsupportedWait) { Write-Output 'up -d --build' } else { Write-Output 'up --wait --wait-timeout' }
    } elseif ($command -eq 'compose config --format json') {
        if ($script:MalformedConfiguration) { Write-Output 'not-json'; return }
        $image = $script:ResolvedImage
        if ($env:DUGRES_IMAGE) { $image = $env:DUGRES_IMAGE }
        Write-Output (@{ services = @{ db = @{ image = $image } } } | ConvertTo-Json -Depth 4 -Compress)
    }
}

function Reset-StartupFixture {
    $script:Calls.Clear()
    $script:FailureCommand = ''
    $script:ResolvedImage = 'dugres/db:development'
    $script:UnsupportedWait = $false
    $script:MalformedConfiguration = $false
    $script:NativeDiagnostic = $null
    [Environment]::SetEnvironmentVariable('DUGRES_IMAGE', $null, 'Process')
    Get-ChildItem -LiteralPath $script:Fixture -Force | Remove-Item -Recurse -Force
    [System.IO.File]::WriteAllText((Join-Path $script:Fixture '.env.example'), "DUGRES_IMAGE=dugres/db:development`n")
}

function Invoke-TestStartup {
    param([string[]]$Arguments, [string]$ExpectedFailure = '')
    $log = Join-Path $temporary 'last-output.txt'
    $caught = $null
    try {
        Invoke-DugresStartup -StartupArguments $Arguments -ProjectRoot $script:Fixture *> $log
    } catch {
        $caught = $_.Exception.Message
    }
    if ($ExpectedFailure) {
        Assert-Startup ($null -ne $caught -and $caught.Contains($ExpectedFailure)) ('Wrong expected startup failure: ' + $caught)
    } elseif ($caught) { throw $caught }
    Assert-Startup ((Get-Location).Path -eq $originalLocation) 'Startup did not restore the caller location.'
    $secret = Join-Path $script:Fixture 'secrets/dugres_password.txt'
    if (Test-Path -LiteralPath $secret) {
        $contents = [System.IO.File]::ReadAllText($secret)
        if ($contents.Length -gt 0) {
            Assert-Startup (-not [System.IO.File]::ReadAllText($log).Contains($contents)) 'Password appeared in startup output.'
        }
    }
}

function Test-StartupCase {
    param([string]$Name, [scriptblock]$Body)
    Reset-StartupFixture
    try {
        & $Body
        $null = $results.Add(@{ name = $Name; status = 'passed'; commands = @($script:Calls) })
        Write-Host ('PASS: ' + $Name)
    } catch {
        $null = $results.Add(@{ name = $Name; status = 'failed'; error = $_.Exception.Message; commands = @($script:Calls) })
        throw
    }
}

try {
    Test-StartupCase 'help_has_no_docker_or_secret_side_effects' {
        Invoke-TestStartup -Arguments @('--help')
        Assert-Startup ($script:Calls.Count -eq 0) 'Help called Docker.'
        Assert-Startup (-not (Test-Path -LiteralPath (Join-Path $script:Fixture '.env'))) 'Help created .env.'
        Assert-Startup (-not (Test-Path -LiteralPath (Join-Path $script:Fixture 'secrets'))) 'Help created secrets.'
    }
    Test-StartupCase 'invalid_arguments_fail_before_side_effects' {
        foreach ($arguments in @(@('--unknown'), @('--wait-timeout', '0'), @('--wait-timeout', '3601'), @('--wait-timeout', 'NaN'), @('--image'), @('--image', 'invalid image'))) {
            $failed = $false
            try { Get-DugresStartupOptions -StartupArguments $arguments | Out-Null } catch { $failed = $true }
            Assert-Startup $failed ('Invalid arguments were accepted: ' + ($arguments -join ' '))
        }
        Assert-Startup ($script:Calls.Count -eq 0) 'Argument parsing called Docker.'
    }
    Test-StartupCase 'source_build_precedes_health_wait_and_never_pulls' {
        Invoke-TestStartup -Arguments @()
        Assert-Startup ($script:Calls.Contains('compose build')) 'The source build was omitted.'
        Assert-Startup (-not $script:Calls.Contains('compose pull')) 'Source mode pulled a runtime image.'
        $up = 'compose up -d --no-build --pull never --wait --wait-timeout 180'
        Assert-Startup ($script:Calls.IndexOf('compose build') -lt $script:Calls.IndexOf($up)) 'Startup did not wait until build succeeded.'
        Assert-Startup ($script:Calls.Contains($up)) 'Startup did not wait for service health.'
    }
    Test-StartupCase 'source_build_failure_stops_startup' {
        $script:FailureCommand = 'compose build'
        Invoke-TestStartup -Arguments @() -ExpectedFailure 'source build failed'
        Assert-Startup (-not (@($script:Calls | Where-Object { $_ -like 'compose up -d*' }).Count)) 'Build failure started the service.'
    }
    Test-StartupCase 'explicit_prebuilt_digest_pulls_before_start_and_never_builds' {
        $reference = 'registry.example/dugres@sha256:' + ('a' * 64)
        Invoke-TestStartup -Arguments @('--prebuilt', $reference, '--wait-timeout', '91')
        $up = 'compose up -d --no-build --pull never --wait --wait-timeout 91'
        Assert-Startup ($script:Calls.Contains('compose pull')) 'Prebuilt mode omitted the pull.'
        Assert-Startup ($script:Calls.IndexOf('compose pull') -lt $script:Calls.IndexOf($up)) 'Prebuilt startup preceded pull.'
        Assert-Startup (-not $script:Calls.Contains('compose build')) 'Prebuilt mode built source.'
        Assert-Startup (-not $env:DUGRES_IMAGE) 'The explicit image override leaked after startup.'
    }
    Test-StartupCase 'configured_compose_prebuilt_image_is_honored' {
        $script:ResolvedImage = 'registry.example/dugres:testing'
        Invoke-TestStartup -Arguments @('--prebuilt')
        Assert-Startup ($script:Calls.Contains('compose pull')) 'The configured Compose image was not pulled.'
        Assert-Startup (-not $script:Calls.Contains('compose build')) 'Configured prebuilt mode built source.'
    }
    Test-StartupCase 'environment_prebuilt_image_is_preserved' {
        $env:DUGRES_IMAGE = 'registry.example/dugres:local-choice'
        Invoke-TestStartup -Arguments @('--prebuilt')
        Assert-Startup ($env:DUGRES_IMAGE -eq 'registry.example/dugres:local-choice') 'Startup changed the environment image selection.'
    }
    Test-StartupCase 'unpublished_default_is_not_implicitly_pulled' {
        Invoke-TestStartup -Arguments @('--prebuilt') -ExpectedFailure 'not a verified published image'
        Assert-Startup (-not $script:Calls.Contains('compose pull')) 'The unverified default was pulled.'
        Assert-Startup (-not $script:Calls.Contains('compose build')) 'Rejected prebuilt mode silently built source.'
    }
    Test-StartupCase 'prebuilt_pull_failure_never_builds_or_starts' {
        $script:FailureCommand = 'compose pull'
        Invoke-TestStartup -Arguments @('--prebuilt', 'registry.example/dugres:testing') -ExpectedFailure 'prebuilt image pull failed'
        Assert-Startup (-not $script:Calls.Contains('compose build')) 'Pull failure fell back to a build.'
        Assert-Startup (-not (@($script:Calls | Where-Object { $_ -like 'compose up -d*' }).Count)) 'Pull failure started a stale image.'
    }
    Test-StartupCase 'health_failure_retains_existing_files_without_teardown' {
        New-Item -Path (Join-Path $script:Fixture 'secrets') -ItemType Directory | Out-Null
        $secret = Join-Path $script:Fixture 'secrets/dugres_password.txt'
        $existing = 'existing-test-password-do-not-print'
        [System.IO.File]::WriteAllText($secret, $existing)
        $environmentFile = Join-Path $script:Fixture '.env'
        [System.IO.File]::WriteAllText($environmentFile, "DUGRES_PORT=55432`n")
        $script:FailureCommand = 'compose up -d --no-build --pull never --wait --wait-timeout 180'
        Invoke-TestStartup -Arguments @() -ExpectedFailure 'did not start or become healthy'
        Assert-Startup ([System.IO.File]::ReadAllText($secret) -eq $existing) 'Health failure replaced a password.'
        Assert-Startup ([System.IO.File]::ReadAllText($environmentFile) -eq "DUGRES_PORT=55432`n") 'Health failure replaced .env.'
        Assert-Startup (-not (@($script:Calls | Where-Object { $_ -match '(^| )(down|rm|rmi|prune)( |$)' }).Count)) 'Failure performed destructive cleanup.'
    }
    Test-StartupCase 'daemon_failure_precedes_configuration_and_files' {
        $script:FailureCommand = 'info'
        Invoke-TestStartup -Arguments @() -ExpectedFailure 'Docker Desktop is not ready'
        Assert-Startup ($script:Calls.Count -eq 1) 'Startup continued after daemon failure.'
        Assert-Startup (-not (Test-Path -LiteralPath (Join-Path $script:Fixture 'secrets'))) 'Daemon failure created credentials.'
    }
    Test-StartupCase 'unsupported_compose_wait_fails_before_build' {
        $script:UnsupportedWait = $true
        Invoke-TestStartup -Arguments @() -ExpectedFailure 'Update Docker Desktop'
        Assert-Startup (-not $script:Calls.Contains('compose build')) 'Unsupported Compose proceeded to build.'
    }
    Test-StartupCase 'invalid_compose_json_never_builds_or_starts' {
        $script:MalformedConfiguration = $true
        $failed = $false
        try { Invoke-DugresStartup -StartupArguments @() -ProjectRoot $script:Fixture *> (Join-Path $temporary 'bad-json.txt') } catch { $failed = $true }
        Assert-Startup $failed 'Invalid Compose JSON was accepted.'
        Assert-Startup (-not $script:Calls.Contains('compose build')) 'Invalid Compose JSON proceeded to build.'
    }
    Test-StartupCase 'invalid_existing_secret_is_not_rotated' {
        New-Item -Path (Join-Path $script:Fixture 'secrets') -ItemType Directory | Out-Null
        $secret = Join-Path $script:Fixture 'secrets/dugres_password.txt'
        [System.IO.File]::WriteAllText($secret, 'short')
        Invoke-TestStartup -Arguments @() -ExpectedFailure 'was not replaced'
        Assert-Startup ([System.IO.File]::ReadAllText($secret) -eq 'short') 'Invalid existing secret was rotated.'
        Assert-Startup (-not $script:Calls.Contains('compose build')) 'Invalid secret proceeded to build.'
    }
    Test-StartupCase 'new_random_secret_survives_a_second_start' {
        Invoke-TestStartup -Arguments @()
        $secret = Join-Path $script:Fixture 'secrets/dugres_password.txt'
        $password = [System.IO.File]::ReadAllText($secret)
        Assert-Startup ([Convert]::FromBase64String($password).Length -eq 32) 'New password lacks 32 random input bytes.'
        Invoke-TestStartup -Arguments @()
        Assert-Startup ([System.IO.File]::ReadAllText($secret) -eq $password) 'Second start rotated the password.'
    }
    Test-StartupCase 'failed_cli_image_override_restores_existing_environment' {
        $env:DUGRES_IMAGE = 'registry.example/dugres:previous'
        $script:FailureCommand = 'compose pull'
        Invoke-TestStartup -Arguments @('--prebuilt', 'registry.example/dugres:replacement') -ExpectedFailure 'prebuilt image pull failed'
        Assert-Startup ($env:DUGRES_IMAGE -eq 'registry.example/dugres:previous') 'Failed startup leaked an image override.'
    }
    Test-StartupCase 'disk_usage_diagnostic_failure_does_not_mask_source_build' {
        $script:FailureCommand = 'system df'
        Invoke-TestStartup -Arguments @()
        Assert-Startup ($script:Calls.Contains('compose build')) 'An optional disk diagnostic prevented source build.'
    }
    Test-StartupCase 'real_native_stderr_is_not_itself_a_docker_failure' {
        $script:NativeDiagnostic = 0
        Invoke-DugresDocker -DockerArguments @('native-diagnostic') -Failure 'Controlled Docker failure.' *> (Join-Path $temporary 'native-progress.txt')
        Assert-Startup ($ErrorActionPreference -eq 'Stop') 'Native invocation leaked its error preference.'
    }
    Test-StartupCase 'real_native_nonzero_exit_keeps_contextual_failure' {
        $script:NativeDiagnostic = 19
        $message = ''
        try {
            Invoke-DugresDocker -DockerArguments @('native-diagnostic') -Failure 'Controlled Docker failure.' *> (Join-Path $temporary 'native-failure.txt')
        } catch { $message = $_.Exception.Message }
        Assert-Startup ($message.Contains('Controlled Docker failure. Docker exit code: 19.')) ('Native failure lost command context: ' + $message)
        Assert-Startup ($ErrorActionPreference -eq 'Stop') 'Failed native invocation leaked its error preference.'
    }
    if ($env:OS -eq 'Windows_NT') {
        $project = Split-Path -Parent $PSScriptRoot
        Push-Location -LiteralPath $project
        try {
            & cmd.exe /d /c 'start.bat --help' *> (Join-Path $temporary 'batch-help.txt')
            Assert-Startup ($LASTEXITCODE -eq 0) 'The actual batch wrapper rejected --help.'
            & cmd.exe /d /c 'start.bat --unknown' *> (Join-Path $temporary 'batch-error.txt')
            Assert-Startup ($LASTEXITCODE -ne 0) 'The actual batch wrapper lost the helper failure code.'
            $report.windows_batch_wrapper_verified = $true
            $report.windows_powershell_5_1_verified = $PSVersionTable.PSVersion.Major -eq 5 -and $PSVersionTable.PSVersion.Minor -eq 1
        } finally { Pop-Location }
    }
    $report.status = 'passed'
    Write-Host ('PASS: ' + $results.Count + ' PowerShell startup command-flow tests; Windows/Docker product acceptance remains unrun.')
} catch {
    $report.error = $_.Exception.Message
    throw
} finally {
    [Environment]::SetEnvironmentVariable('DUGRES_IMAGE', $originalImage, 'Process')
    Remove-Item function:global:docker -ErrorAction SilentlyContinue
    Remove-Item -LiteralPath $temporary -Recurse -Force
    if ($ReportDirectory) {
        New-Item -Path $ReportDirectory -ItemType Directory -Force | Out-Null
        $report.harness_sha256 = (Get-FileHash -LiteralPath $PSCommandPath -Algorithm SHA256).Hash.ToLowerInvariant()
        $helper = Join-Path (Split-Path -Parent $PSScriptRoot) 'tools/windows-start.ps1'
        $report.helper_sha256 = (Get-FileHash -LiteralPath $helper -Algorithm SHA256).Hash.ToLowerInvariant()
        $json = $report | ConvertTo-Json -Depth 8
        [System.IO.File]::WriteAllText((Join-Path $ReportDirectory 'windows-startup-test.json'), $json + [Environment]::NewLine, (New-Object System.Text.UTF8Encoding $false))
    }
}
