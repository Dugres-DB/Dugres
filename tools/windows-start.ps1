# SPDX-License-Identifier: MIT
#requires -Version 5.1
# Keep this helper compatible with Windows PowerShell 5.1.

function Get-DugresStartupOptions {
    param([string[]]$StartupArguments)
    $options = @{ Prebuilt = $false; Image = ''; WaitTimeout = 180; Help = $false }
    for ($index = 0; $index -lt $StartupArguments.Count; $index++) {
        switch ($StartupArguments[$index]) {
            '--prebuilt' {
                $options.Prebuilt = $true
                if ($index + 1 -lt $StartupArguments.Count -and -not $StartupArguments[$index + 1].StartsWith('-')) {
                    $index++
                    $options.Image = $StartupArguments[$index]
                }
            }
            '--image' {
                if ($index + 1 -ge $StartupArguments.Count) { throw '--image requires an image reference.' }
                $index++
                $options.Image = $StartupArguments[$index]
            }
            '--wait-timeout' {
                if ($index + 1 -ge $StartupArguments.Count) { throw '--wait-timeout requires seconds between 1 and 3600.' }
                $index++
                $seconds = 0
                if (-not [int]::TryParse($StartupArguments[$index], [ref]$seconds) -or $seconds -lt 1 -or $seconds -gt 3600) {
                    throw '--wait-timeout requires seconds between 1 and 3600.'
                }
                $options.WaitTimeout = $seconds
            }
            '--help' { $options.Help = $true }
            '-h' { $options.Help = $true }
            default { throw ('Unknown startup argument: ' + $StartupArguments[$index] + '. Use start.bat --help.') }
        }
    }
    if ($options.Image -and $options.Image -notmatch '^[A-Za-z0-9][A-Za-z0-9._:/@-]*$') {
        throw 'The image reference must not contain whitespace, quotes or shell metacharacters.'
    }
    return $options
}

function Invoke-DugresDocker {
    param([string[]]$DockerArguments, [string]$Failure, [switch]$Capture)
    $previousPreference = $ErrorActionPreference
    try {
        # Windows PowerShell can turn native stderr into ErrorRecords when a
        # caller redirects streams. Build progress on stderr is not a failure;
        # inspect the native exit code before raising our contextual error.
        $ErrorActionPreference = 'Continue'
        if ($Capture) {
            $output = & docker @DockerArguments
        } else {
            & docker @DockerArguments | Out-Host
        }
    } finally {
        $ErrorActionPreference = $previousPreference
    }
    if ($LASTEXITCODE -ne 0) { throw ($Failure + ' Docker exit code: ' + $LASTEXITCODE + '.') }
    if ($Capture) { return ($output -join [Environment]::NewLine) }
}

function Initialize-DugresStartupFiles {
    param([string]$ProjectRoot)
    $environmentFile = Join-Path $ProjectRoot '.env'
    if (-not (Test-Path -LiteralPath $environmentFile)) {
        Copy-Item -LiteralPath (Join-Path $ProjectRoot '.env.example') -Destination $environmentFile -ErrorAction Stop
    }
    $secretDirectory = Join-Path $ProjectRoot 'secrets'
    if (-not (Test-Path -LiteralPath $secretDirectory)) {
        New-Item -Path $secretDirectory -ItemType Directory -ErrorAction Stop | Out-Null
    }
    $secret = Join-Path $secretDirectory 'dugres_password.txt'
    if (-not (Test-Path -LiteralPath $secret)) {
        $bytes = New-Object byte[] 32
        $random = [System.Security.Cryptography.RandomNumberGenerator]::Create()
        $stream = $null
        try {
            $random.GetBytes($bytes)
            $encoded = [System.Text.Encoding]::ASCII.GetBytes([Convert]::ToBase64String($bytes))
            # CreateNew prevents an unexpected competing startup from replacing
            # an existing password. Never echo its contents or rotate it here.
            $stream = [System.IO.File]::Open($secret, [System.IO.FileMode]::CreateNew, [System.IO.FileAccess]::Write, [System.IO.FileShare]::None)
            $stream.Write($encoded, 0, $encoded.Length)
            $stream.Flush()
            Write-Host 'Created secrets\dugres_password.txt; its contents are not printed.'
        } catch [System.IO.IOException] {
            if (-not [System.IO.File]::Exists($secret)) { throw }
        } finally {
            if ($null -ne $stream) { $stream.Dispose() }
            $random.Dispose()
            [Array]::Clear($bytes, 0, $bytes.Length)
        }
    }
    $password = [System.IO.File]::ReadAllText($secret)
    if ($password.Length -lt 16 -or $password.IndexOfAny([char[]]"`r`n`0") -ge 0) {
        throw 'The existing database password file must contain at least 16 characters without newline or NUL bytes. It was not replaced.'
    }
    $password = $null
}

function Show-DugresBuildRequirements {
    Write-Host 'The first source build compiles PostgreSQL, Arrow, Velox, GoogleTest and the required extensions.'
    Write-Host 'Allow several hours and substantial space for source trees, build intermediates and Docker image layers.'
    Write-Host 'The clean-build time and minimum disk requirement have not yet been established.'
    Write-Host 'Check Docker Desktop disk-image capacity under Settings before a first build; a warm cache can reduce later builds.'
    try {
        $drive = New-Object System.IO.DriveInfo ([System.IO.Path]::GetPathRoot((Get-Location).ProviderPath))
        Write-Host ('Current source-drive free space: {0:N1} GiB. Docker Desktop may use a different drive.' -f ($drive.AvailableFreeSpace / 1GB))
    } catch {
        Write-Host 'The source-drive free space could not be read; check it in Windows Explorer.'
    }
    try {
        Invoke-DugresDocker -DockerArguments @('system', 'df') -Failure 'Could not inspect Docker disk usage.'
    } catch {
        Write-Host 'Docker disk usage was unavailable; check Docker Desktop disk allocation manually.'
    }
}

function Invoke-DugresStartup {
    param([string[]]$StartupArguments, [string]$ProjectRoot = (Split-Path -Parent $PSScriptRoot))
    $options = Get-DugresStartupOptions -StartupArguments $StartupArguments
    if ($options.Help) {
        Write-Host 'Usage: start.bat [--prebuilt [IMAGE]] [--image IMAGE] [--wait-timeout SECONDS]'
        Write-Host 'Default: build the runtime image from source, then wait for the database health check.'
        Write-Host '--prebuilt: pull the configured image first and never fall back to a source build.'
        Write-Host 'Select an actually published image with IMAGE, DUGRES_IMAGE or a configured .env.'
        Write-Host 'No verified public DUGRES registry image is currently established by this source checkout.'
        return
    }
    if (-not (Get-Command docker -ErrorAction SilentlyContinue)) { throw 'Docker Desktop with Docker Compose v2 is required.' }
    Push-Location -LiteralPath $ProjectRoot -ErrorAction Stop
    $oldImage = [Environment]::GetEnvironmentVariable('DUGRES_IMAGE', 'Process')
    try {
        if ($options.Image) { $env:DUGRES_IMAGE = $options.Image }
        $null = Invoke-DugresDocker -DockerArguments @('info') -Failure 'Docker Desktop is not ready. Start it and try again.' -Capture
        $null = Invoke-DugresDocker -DockerArguments @('compose', 'version') -Failure 'Docker Compose v2 is required.' -Capture
        $help = Invoke-DugresDocker -DockerArguments @('compose', 'up', '--help') -Failure 'Could not inspect Docker Compose startup options.' -Capture
        if ($help -notmatch '--wait-timeout') { throw 'Update Docker Desktop: Docker Compose up --wait and --wait-timeout are required.' }
        Initialize-DugresStartupFiles -ProjectRoot $ProjectRoot
        $configuration = Invoke-DugresDocker -DockerArguments @('compose', 'config', '--format', 'json') -Failure 'The Compose configuration is invalid; check .env and docker-compose.yml.' -Capture
        $configuration = $configuration | ConvertFrom-Json -ErrorAction Stop
        $image = [string]$configuration.services.db.image
        if (-not $image -or $image -notmatch '^[A-Za-z0-9][A-Za-z0-9._:/@-]*$') { throw 'The Compose db service must resolve to a valid image reference.' }
        Write-Host ('Selected database image: ' + $image)
        if ($options.Prebuilt) {
            if ($image -eq 'dugres/db:development' -and -not $options.Image -and -not $oldImage) {
                throw 'The default image is a local build tag, not a verified published image. Supply start.bat --prebuilt IMAGE or explicitly configure DUGRES_IMAGE.'
            }
            Write-Host 'Pulling the configured prebuilt image. This mode never compiles source.'
            Invoke-DugresDocker -DockerArguments @('compose', 'pull') -Failure 'The prebuilt image pull failed. Check the selected registry reference, network and registry access. No source build was attempted.'
        } else {
            Show-DugresBuildRequirements
            Invoke-DugresDocker -DockerArguments @('compose', 'build') -Failure 'The DUGRES source build failed. Review the build output and Docker Desktop disk capacity. No startup was attempted.'
        }
        Invoke-DugresDocker -DockerArguments @('compose', 'up', '-d', '--no-build', '--pull', 'never', '--wait', '--wait-timeout', [string]$options.WaitTimeout) -Failure 'DUGRES did not start or become healthy. Inspect docker compose ps and docker compose logs --tail 100. Existing volumes and credentials were retained.'
        Write-Host 'DUGRES passed the Compose service health check.'
        Write-Host 'Open SQL with: docker compose exec db dugres-ctl sql'
        Write-Host 'Stop with: stop.bat'
    } finally {
        [Environment]::SetEnvironmentVariable('DUGRES_IMAGE', $oldImage, 'Process')
        Pop-Location
    }
}

if ($MyInvocation.InvocationName -ne '.') {
    $ErrorActionPreference = 'Stop'
    try {
        Invoke-DugresStartup -StartupArguments $args
    } catch {
        Write-Host ('DUGRES startup failed: ' + $_.Exception.Message)
        exit 1
    }
}
