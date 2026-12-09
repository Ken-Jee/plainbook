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
#   PLAINBOOK_USE          docker, to use Docker Desktop instead of WSL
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
    $Startup = Join-Path ([Environment]::GetFolderPath('Startup')) 'Plainbook (WSL).lnk'
    $Url = "http://127.0.0.1:$Port"


    function Test-Docker {
        if (-not (Get-Command docker -ErrorAction SilentlyContinue)) { return $false }
        & docker info --format '{{.ServerVersion}}' *> $null
        return $LASTEXITCODE -eq 0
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
        $compose = Join-Path $Home_ 'compose.yaml'
        Say 'Getting Plainbook for Docker...'
        Invoke-WebRequest -Uri "$Base/compose.yaml" -OutFile $compose -UseBasicParsing
        $env:MONEYHUB_PORT = "$Port"
        if ($Version) { $env:PLAINBOOK_VERSION = $Version.TrimStart('v') } else { Remove-Item Env:PLAINBOOK_VERSION -ErrorAction SilentlyContinue }
        & docker compose -p plainbook -f $compose pull app
        if ($LASTEXITCODE -ne 0) { Exit-WithMessage 'could not download the Plainbook image.' }
        & docker compose -p plainbook -f $compose up -d
        if ($LASTEXITCODE -ne 0) { Exit-WithMessage 'Docker could not start Plainbook.' }
        if (-not (Wait-Healthy)) { Exit-WithMessage "Plainbook did not answer on $Url. See: docker compose -p plainbook logs app" }
        $code = (& docker compose -p plainbook -f $compose exec -T app moneyhub setup-code 2>&1) -join "`n"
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
        $compose = Join-Path $Home_ 'compose.yaml'
        if (-not (Test-Path $compose)) { return $false }
        $downArgs = @('compose', '-p', 'plainbook', '-f', $compose, 'down')
        if ($DeleteData) { $downArgs += '--volumes' }
        & docker @downArgs
        Remove-Item $compose
        return $true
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
        $script = "curl -fsSL $Base/install.sh | PLAINBOOK_NO_BROWSER=1 sh -s -- $flags"
        if ((Invoke-Wsl -Distro $Distro -Script $script) -ne 0) {
            Exit-WithMessage ("the installer in $Distro stopped; see the messages above. Where they suggest --force, " +
                "set `$env:PLAINBOOK_FORCE = 1 and run this line again.")
        }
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

    # Removes a WSL install, through its own `plainbook uninstall`. Returns $false when WSL has none.
    function Uninstall-Wsl([string]$Distro) {
        $found = $false
        # No double quotes in these (see Enable-Systemd); a ~ path is never split at spaces.
        if ((Invoke-Wsl -Distro $Distro -Script 'test -f ~/.local/bin/plainbook') -eq 0) {
            $flags = 'uninstall'
            if ($DeleteData) { $flags += ' --delete-data' }
            if ((Invoke-Wsl -Distro $Distro -Script "~/.local/bin/plainbook $flags") -ne 0) {
                Exit-WithMessage "the uninstall in $Distro stopped; see the messages above."
            }
            $found = $true
        }
        if (Test-Path $Startup) { Remove-Item $Startup; $found = $true }
        Close-KeepAlive $Distro
        return $found
    }

    # ---- Pick a way ------------------------------------------------------------------------------------
    $docker = Test-Docker
    $distro = Get-WslDistro
    if ($distro -match '^docker-desktop') {
        Exit-WithMessage "WSL's default is Docker's own distribution. Set your Linux as the default (for example: wsl --set-default Ubuntu) and run this line again."
    }
    $use = "$env:PLAINBOOK_USE"
    if (-not $use) {
        # WSL unless Docker was asked for; an update keeps an earlier Docker install on Docker.
        $use = if (Test-Path (Join-Path $Home_ 'compose.yaml')) { 'docker' } else { 'wsl' }
    }

    if ($Uninstall) {
        $removed = $false
        if ($docker) { $removed = Uninstall-Docker }
        if ($distro -and (Uninstall-Wsl $distro)) { $removed = $true }
        if (-not $removed) { Say 'Plainbook: nothing to remove.' }
        return
    }
    if ($use -eq 'docker') {
        if (-not $docker) { Exit-WithMessage 'Docker Desktop is not running. Start it, then run this line again.' }
        Install-WithDocker
    } elseif ($distro) {
        Install-InWsl $distro
    } else {
        Install-Wsl
    }
}
