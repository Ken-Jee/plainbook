# Plainbook installer for Windows. In PowerShell (no admin needed, except once to set up WSL):
#
#   irm https://github.com/Ken-Jee/plainbook/releases/latest/download/install.ps1 | iex
#
# Plainbook's server runs on Linux, so on Windows it runs in WSL (Windows Subsystem for Linux), using
# install.sh there. Without WSL, this starts WSL's set-up and asks you to restart and run the same line
# again. Docker is optional: PLAINBOOK_USE=docker runs it in Docker Desktop instead.
#
# Options, set before the line above, for example  $env:PLAINBOOK_PORT = 8200
#   PLAINBOOK_PORT         serve on 127.0.0.1:PORT (default 8151)
#   PLAINBOOK_VERSION      install that release, like v0.1.0 (default: the latest)
#   PLAINBOOK_USE          docker or wsl (required to choose between two installs)
#   PLAINBOOK_DISTRO       original WSL distribution for an older install
#   PLAINBOOK_UNINSTALL    1 to remove Plainbook; your data stays
#   PLAINBOOK_DELETE_DATA  1, with PLAINBOOK_UNINSTALL, to delete your data too
#   PLAINBOOK_FORCE        1 to pass --force to install.sh in WSL (when it says so)
# Run it again to update.

& {
    $ErrorActionPreference = 'Stop'
    Set-StrictMode -Version 3.0
    $Repo = 'Ken-Jee/plainbook'
    $Releases = "https://github.com/$Repo/releases"
    function Say {
        # An installer talks to the person running it, so it writes to the host.
        [Diagnostics.CodeAnalysis.SuppressMessageAttribute('PSAvoidUsingWriteHost', '')]
        param([string]$Text)
        Write-Host $Text
    }
    function Exit-WithMessage([string]$Text) { Say "Plainbook: $Text"; throw 'Plainbook was not installed.' }

    $Port = 8151
    if ($env:PLAINBOOK_PORT) {
        if ($env:PLAINBOOK_PORT -cnotmatch '^[1-9][0-9]{0,4}\z' -or [int]$env:PLAINBOOK_PORT -gt 65535) {
            Exit-WithMessage "PLAINBOOK_PORT wants a number from 1 to 65535, not '$env:PLAINBOOK_PORT'."
        }
        $Port = [int]$env:PLAINBOOK_PORT
    }
    $Version = "$env:PLAINBOOK_VERSION"
    if ($Version) {
        if ($Version -cnotmatch '^v?[0-9]+\.[0-9]+\.[0-9]+(-[0-9A-Za-z][0-9A-Za-z.-]*)?\z') {
            Exit-WithMessage "PLAINBOOK_VERSION wants a release like v0.1.0, not '$Version'."
        }
        $Version = 'v' + $Version.TrimStart('v')
    }
    # The installer, compose.yaml and the programs all come from the same release.
    $Base = if ($Version) { "$Releases/download/$Version" } else { "$Releases/latest/download" }
    $Uninstall = $env:PLAINBOOK_UNINSTALL -eq '1'
    $DeleteData = $env:PLAINBOOK_DELETE_DATA -eq '1'
    $Force = $env:PLAINBOOK_FORCE -eq '1'
    $Home_ = Join-Path $env:LOCALAPPDATA 'Plainbook'
    $DockerRecord = Join-Path $Home_ 'docker.json'
    $WslRecord = Join-Path $Home_ 'wsl.json'
    $compose = Join-Path $Home_ 'compose.yaml'
    $Project = 'plainbook'
    $Url = "http://127.0.0.1:$Port"


    function Save-Target($Record, $Path) {
        New-Item -ItemType Directory -Force -Path $Home_ | Out-Null
        $Record | ConvertTo-Json | Set-Content -LiteralPath "$Path.new" -Encoding UTF8
        Move-Item -LiteralPath "$Path.new" -Destination $Path -Force
    }

    function Confirm-Deletion([string]$Target) {
        if (-not $DeleteData) { return }
        Say "This will permanently delete $Target."
        if ((Read-Host 'Type DELETE to continue') -cne 'DELETE') { Exit-WithMessage 'nothing was removed.' }
    }

    # A file's SHA-256 from the release's SHA256SUMS, which lists every file this script fetches.
    function Get-Checksum([string]$Name) {
        $file = [IO.Path]::GetTempFileName()
        try {
            Invoke-WebRequest -Uri "$Base/SHA256SUMS" -OutFile $file -UseBasicParsing
            foreach ($line in Get-Content -LiteralPath $file) {
                if ($line -cmatch '^([0-9a-f]{64}) [ *](\S+)$' -and $Matches[2] -ceq $Name) { return $Matches[1] }
            }
        } finally { Remove-Item -LiteralPath $file -Force }
        Exit-WithMessage "SHA256SUMS has no line for $Name."
    }

    # The default WSL distribution's name, or $null when WSL or a distribution is missing.
    function Get-WslDistro {
        if (-not (Get-Command wsl.exe -ErrorAction SilentlyContinue)) { return $null }
        $env:WSL_UTF8 = '1'
        $lines = & wsl.exe --list --verbose 2>$null
        if ($LASTEXITCODE -ne 0 -or -not $lines) { return $null }
        foreach ($line in $lines) {
            $clean = ($line -replace "`0", '').Trim()
            if ($clean -match '^\*\s+(\S+)') { return $Matches[1] }
        }
        return $null
    }

    function Invoke-Wsl([string]$Distro, [string]$Script, [string]$User) {
        $wslArgs = @('--distribution', $Distro)
        if ($User) { $wslArgs += @('--user', $User) }
        # Shown, not returned: the caller gets only the exit code.
        & wsl.exe @wslArgs --exec sh -c $Script | Out-Host
        return $LASTEXITCODE
    }

    function Wait-Healthy {
        for ($i = 0; $i -lt 90; $i++) {
            try {
                $r = Invoke-WebRequest -Uri "$Url/api/health" -UseBasicParsing -TimeoutSec 3
                if ($r.StatusCode -eq 200) { return $true }
            } catch { $null = $_ }
            Start-Sleep -Seconds 1
        }
        return $false
    }

    # ---- Docker Desktop --------------------------------------------------------------------------------
    function Install-WithDocker {
        New-Item -ItemType Directory -Force -Path $Home_ | Out-Null
        Say 'Getting Plainbook for Docker...'
        $want = Get-Checksum 'compose.yaml'
        Invoke-WebRequest -Uri "$Base/compose.yaml" -OutFile "$compose.new" -UseBasicParsing
        if ((Get-FileHash -LiteralPath "$compose.new" -Algorithm SHA256).Hash -ne $want) {
            Remove-Item -LiteralPath "$compose.new"
            Exit-WithMessage 'compose.yaml is damaged or was changed (SHA-256 mismatch); nothing was installed.'
        }
        $env:MONEYHUB_PORT = "$Port"
        if ($Version) { $env:PLAINBOOK_VERSION = $Version.TrimStart('v') } else { Remove-Item Env:PLAINBOOK_VERSION -ErrorAction SilentlyContinue }
        & docker compose -p $Project -f "$compose.new" pull app
        if ($LASTEXITCODE -ne 0) { Exit-WithMessage 'could not download the Plainbook image.' }
        Save-Target @{backend='docker'; project=$Project; engine=$engine} $DockerRecord
        Move-Item -LiteralPath "$compose.new" -Destination $compose -Force
        & docker compose -p $Project -f $compose up -d
        if ($LASTEXITCODE -ne 0) { Exit-WithMessage 'Docker could not start Plainbook.' }
        if (-not (Wait-Healthy)) { Exit-WithMessage "Plainbook did not answer on $Url yet. After an update it may still be saving and upgrading your data, so try that page again in a few minutes. If it stays away, see: docker compose -p plainbook logs app" }
        $code = (& docker compose -p $Project -f $compose exec -T app moneyhub setup-code 2>&1) -join "`n"
        Say ''
        Say 'Plainbook is running in Docker Desktop.'
        Say ''
        Say "  Open:        $Url"
        if ($code -match 'setup code (\S+)') {
            Say "  Setup code:  $($Matches[1])   (enter it once, to create your password)"
        } else {
            Say '  Sign in with your password.'
        }
        Say ''
        Say 'It starts with Docker Desktop. Update: run the same line again.'
        Say "Remove: `$env:PLAINBOOK_UNINSTALL=1, then the same line (your data stays in Docker)."
        Start-Process $Url
    }

    function Uninstall-Docker {
        if (-not (Test-Path $compose)) { Exit-WithMessage 'Cannot find compose.yaml for this Docker installation.' }
        Confirm-Deletion "Docker project $Project on $engine, including its data, bank-key and helper volumes"
        $downArgs = @('compose', '-p', $Project, '-f', $compose, 'down')
        if ($DeleteData) { $downArgs += '--volumes' }
        & docker @downArgs
        if ($LASTEXITCODE -ne 0) { Exit-WithMessage 'Docker could not remove Plainbook. Your files were kept. Try again.' }
        if (Test-Path $DockerRecord) { Remove-Item -LiteralPath $DockerRecord }
        Remove-Item -LiteralPath $compose
    }

    # ---- WSL -------------------------------------------------------------------------------------------
    function Install-Wsl {
        Say 'Plainbook runs in WSL (Windows Subsystem for Linux), which is not set up on this PC yet.'
        Say 'Windows will now ask for permission to install it, with Ubuntu.'
        Start-Process wsl.exe -ArgumentList '--install' -Verb RunAs -Wait
        Say ''
        Say 'Next: restart your computer. Ubuntu then opens and asks you to pick a user name and password.'
        Say 'After that, run the same line again:'
        Say "  irm $Releases/latest/download/install.ps1 | iex"
    }

    function Enable-Systemd([string]$Distro) {
        if ((Invoke-Wsl -Distro $Distro -Script 'test -d /run/systemd/system') -eq 0) { return }
        Say "Plainbook runs best with systemd turned on in WSL, so it restarts by itself if it stops."
        $answer = Read-Host "Turn it on now? This restarts $Distro and stops anything running in it [Y/n]"
        if ($answer -match '^[Nn]') { return }
        # Only single quotes inside: Windows PowerShell 5.1 mangles double quotes in native arguments.
        $script = "f=/etc/wsl.conf; touch `$f; if grep -q '^systemd=' `$f; then sed -i 's/^systemd=.*/systemd=true/' `$f; " +
                  "elif grep -q '^\[boot\]' `$f; then sed -i '/^\[boot\]/a systemd=true' `$f; else printf '\n[boot]\nsystemd=true\n' >> `$f; fi"
        if ((Invoke-Wsl -Distro $Distro -Script $script -User 'root') -ne 0) { Say 'Could not turn on systemd; carrying on without it.'; return }
        & wsl.exe --terminate $Distro | Out-Null
    }

    # A hidden WSL session at sign-in: it starts Plainbook and keeps WSL running. Its `sleep` has an
    # unusual length, so that an uninstall can find and stop it.
    # (A Startup-folder shortcut, because a sign-in Scheduled Task may need an administrator.)
    $KeepAlive = 'sleep 2147483647'
    function Add-StartupShortcut([string]$Distro) {
        $shell = New-Object -ComObject WScript.Shell
        $link = $shell.CreateShortcut($Startup)
        $link.TargetPath = Join-Path $env:SystemRoot 'System32\conhost.exe'
        $link.Arguments = "--headless wsl.exe --distribution $Distro --exec sh -c `"`$HOME/.local/bin/plainbook start; exec $KeepAlive`""
        $link.WindowStyle = 7
        $link.Description = 'Starts Plainbook in WSL when you sign in'
        $link.Save()
    }

    function Install-InWsl([string]$Distro) {
        if ((Invoke-Wsl -Distro $Distro -Script 'command -v curl >/dev/null') -ne 0) {
            Exit-WithMessage "curl is missing in $Distro. Open it and run: sudo apt install curl   then run this line again."
        }
        Enable-Systemd $Distro
        $flags = "--port $Port"
        if ($Version) { $flags += " --version $Version" }
        if ($Force) { $flags += ' --force' }
        $want = Get-Checksum 'install.sh'
        # A file, not a pipe: sh reports success for an empty pipe, so a failed download would look like a finished install.
        # Only single quotes inside, as in Enable-Systemd.
        $script = "curl -fsSL --proto '=https' --proto-redir '=https' --tlsv1.2 -o ~/.plainbook-install.sh $Base/install.sh || exit 1; " +
                  "if [ x`$(sha256sum < ~/.plainbook-install.sh | cut -d ' ' -f 1) != x$want ]; then rm -f ~/.plainbook-install.sh; " +
                  "echo 'Plainbook: install.sh is damaged or was changed (SHA-256 mismatch); nothing was installed.'; exit 1; fi; " +
                  "PLAINBOOK_NO_BROWSER=1 sh ~/.plainbook-install.sh $flags && rm -f ~/.plainbook-install.sh"
        if ((Invoke-Wsl -Distro $Distro -Script $script) -ne 0) {
            Exit-WithMessage ("the installer in $Distro stopped; see the messages above. Where they suggest --force, " +
                "set `$env:PLAINBOOK_FORCE = 1 and run this line again.")
        }
        Save-Target @{backend='wsl'; distro=$Distro} $WslRecord
        Add-StartupShortcut $Distro
        Close-KeepAlive $Distro
        Start-Process -FilePath $Startup   # now, as at each sign-in
        Say 'On Windows, Plainbook starts when you sign in (a hidden WSL session keeps it running).'
        if (Wait-Healthy) { Start-Process $Url } else { Say "Windows can't reach $Url yet; open it in a minute." }
    }

    # Stops the hidden sessions that the Startup shortcut started (only this user's).
    function Close-KeepAlive([string]$Distro) {
        $script = 'for p in /proc/[0-9]*; do case $(tr ''\000'' '' '' < $p/cmdline 2>/dev/null) in ' +
                  "'$KeepAlive ') kill `${p#/proc/} 2>/dev/null ;; esac; done; true"
        Invoke-Wsl -Distro $Distro -Script $script | Out-Null
    }

    function Uninstall-Wsl([string]$Distro) {
        if ((Invoke-Wsl -Distro $Distro -Script 'test -f ~/.local/bin/plainbook') -ne 0) {
            Exit-WithMessage "Could not find Plainbook in $Distro. Check that distribution and try again."
        }
        $flags = 'uninstall'
        if ($DeleteData) {
            Confirm-Deletion "Plainbook data, settings and bank key for the Linux user in WSL distribution $Distro"
            $flags += ' --delete-data'
        }
        if ((Invoke-Wsl -Distro $Distro -Script "~/.local/bin/plainbook $flags") -ne 0) {
            Exit-WithMessage "the uninstall in $Distro stopped; see the messages above."
        }
        if (Test-Path $Startup) { Remove-Item -LiteralPath $Startup }
        Close-KeepAlive $Distro
        if (Test-Path $WslRecord) { Remove-Item -LiteralPath $WslRecord }
    }

    # Select one installation before asking either backend to do anything.
    $use = "$env:PLAINBOOK_USE"
    if ($use -and $use -notin @('docker','wsl')) { Exit-WithMessage 'Set PLAINBOOK_USE to docker or wsl.' }
    if ($use -ne 'docker') {
        $Startup = Join-Path ([Environment]::GetFolderPath('Startup')) 'Plainbook (WSL).lnk'
        if (-not $use) {
            $hasDocker = (Test-Path $DockerRecord) -or (Test-Path $compose)
            $hasWsl = (Test-Path $WslRecord) -or (Test-Path $Startup)
            if ($hasDocker -and $hasWsl) { Exit-WithMessage 'Both installations exist. Set PLAINBOOK_USE to docker or wsl.' }
            $use = if ($hasDocker) { 'docker' } else { 'wsl' }
        }
    }
    if ($use -eq 'docker') {
        if (-not (Get-Command docker -ErrorAction SilentlyContinue)) { Exit-WithMessage 'Install Docker Desktop first.' }
        $engine = & docker info --format '{{.ID}}'
        if ($LASTEXITCODE -ne 0 -or -not $engine) { Exit-WithMessage 'Start Docker Desktop and try again.' }
        if (Test-Path $DockerRecord) {
            $record = Get-Content -LiteralPath $DockerRecord -Raw | ConvertFrom-Json
            if ($record.backend -ne 'docker' -or $record.project -cne $Project -or $record.engine -cne $engine) {
                Exit-WithMessage 'Switch back to the Docker engine that runs this Plainbook installation.'
            }
        }
        if ($Uninstall) { Uninstall-Docker } else { Install-WithDocker }
        return
    }

    $distro = "$env:PLAINBOOK_DISTRO"
    if (Test-Path $WslRecord) {
        $record = Get-Content -LiteralPath $WslRecord -Raw | ConvertFrom-Json
        if ($record.backend -ne 'wsl' -or -not $record.distro -or ($distro -and $record.distro -ne $distro)) {
            Exit-WithMessage 'Check the saved WSL distribution before continuing.'
        }
        $distro = $record.distro
    } elseif (-not $distro) {
        if ($Uninstall -or (Test-Path $Startup)) {
            Exit-WithMessage 'Set PLAINBOOK_DISTRO to the Linux distribution where you installed Plainbook.'
        }
        $distro = Get-WslDistro
    }
    if ($distro -and ($distro -match '^docker-desktop' -or $distro -notmatch '^[A-Za-z0-9][A-Za-z0-9._-]*$')) {
        Exit-WithMessage 'Choose a Linux distribution with PLAINBOOK_DISTRO.'
    }
    if ($Uninstall) { Uninstall-Wsl $distro }
    elseif ($distro) { Install-InWsl $distro }
    else { Install-Wsl }
}
