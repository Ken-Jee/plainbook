# Run with pwsh -NoProfile -File tests/install/windows.ps1 in a disposable Linux container.
# No real Compose project, WSL distribution, startup folder or network.
$ErrorActionPreference = 'Stop'
$root = Join-Path ([IO.Path]::GetTempPath()) ([guid]::NewGuid().ToString())
$env:LOCALAPPDATA = $root
$dir = New-Item -Type Directory -Path "$root/Plainbook" -Force
$scriptText = (Get-Content "$PSScriptRoot/../../install.ps1" -Raw).Replace("[Environment]::GetFolderPath('Startup')", '$env:LOCALAPPDATA')
$installer = [scriptblock]::Create($scriptText)
$env:PLAINBOOK_UNINSTALL = '1'
$env:PLAINBOOK_DELETE_DATA = '1'
$env:PLAINBOOK_USE = 'docker'
$env:PLAINBOOK_DISTRO = ''
$env:PLAINBOOK_PORT = ''
$env:PLAINBOOK_VERSION = ''
$script:calls = @()
$script:failDown = $true
$script:answer = 'DELETE'
function Read-Host { return $script:answer }
function docker {
    $script:calls += "docker $args"
    $global:LASTEXITCODE = 0
    if ($args[0] -eq 'info') { return 'local-engine' }
    if ($args -contains 'down' -and $script:failDown) { $global:LASTEXITCODE = 42 }
}
function wsl.exe {
    $script:calls += "wsl $args"
    $global:LASTEXITCODE = 0
    if ($args -contains '--list') { return '* docker-desktop Running 2' }
}
function Expect-Refusal {
    $failed = $false
    try { & $installer } catch { $failed = $true }
    if (-not $failed) { throw 'Expected the installer to stop' }
}
try {
    'services: {}' | Set-Content "$dir/compose.yaml"
    '{"backend":"docker","project":"plainbook","engine":"local-engine"}' | Set-Content "$dir/docker.json"
    '{"backend":"wsl","distro":"Ubuntu"}' | Set-Content "$dir/wsl.json"
    $env:PLAINBOOK_USE = ''
    Expect-Refusal
    if ($script:calls.Count) { throw 'Ambiguous target ran commands' }
    $env:PLAINBOOK_USE = 'docker'
    $script:answer = 'no'
    Expect-Refusal
    if ($script:calls -match 'down') { throw 'Unconfirmed deletion' }
    $script:answer = 'DELETE'
    Expect-Refusal
    if (-not ($script:calls -match 'down --volumes') -or -not (Test-Path "$dir/compose.yaml") -or
        -not (Test-Path "$dir/docker.json")) { throw 'Cannot retry Docker removal' }
    $script:failDown = $false
    & $installer
    if (($script:calls -match '^wsl') -or (Test-Path "$dir/compose.yaml") -or
        -not (Test-Path "$dir/wsl.json")) { throw 'Wrong Docker target' }
    $script:calls = @()
    $env:PLAINBOOK_USE = 'wsl'
    & $installer
    if (($script:calls -match '^docker|--list') -or -not ($script:calls -match '--distribution Ubuntu .*uninstall --delete-data')) {
        throw 'Did not use the original WSL distribution'
    }

    # Installing: every file is compared with the release's SHA256SUMS before it is used.
    $env:PLAINBOOK_UNINSTALL = ''
    $env:PLAINBOOK_DELETE_DATA = ''
    $env:PLAINBOOK_DISTRO = 'Ubuntu'
    $env:SystemRoot = $root
    $env:HOME = $root
    $served = New-Item -Type Directory -Path "$root/served"
    'services: {}' | Set-Content "$served/compose.yaml"
    'echo ran > ~/ran' | Set-Content "$served/install.sh"
    function Set-Sums($Compose, $Install) { "$Compose  compose.yaml`n$Install  install.sh" | Set-Content "$served/SHA256SUMS" }
    function Get-Sum($Name) { (Get-FileHash "$served/$Name").Hash.ToLower() }
    function Invoke-WebRequest($Uri, $OutFile, [switch]$UseBasicParsing, $TimeoutSec) {
        if ($OutFile) { Copy-Item "$served/$(Split-Path $Uri -Leaf)" $OutFile } else { @{ StatusCode = 200 } }
    }
    function Start-Process { }
    function New-Object { [pscustomobject]@{} | Add-Member -PassThru ScriptMethod CreateShortcut {
        [pscustomobject]@{ TargetPath=''; Arguments=''; WindowStyle=0; Description='' } | Add-Member -PassThru ScriptMethod Save { } } }
    # The install script runs in a real sh, with a curl that copies the served file.
    New-Item -Type Directory -Path "$root/bin" | Out-Null
    "#!/bin/sh`nwhile [ `$# -gt 1 ]; do [ `$1 = -o ] && out=`$2; shift; done; cp $served/`${1##*/} `$out" | Set-Content "$root/bin/curl"
    chmod +x "$root/bin/curl"
    function wsl.exe {
        $global:LASTEXITCODE = 0
        if ($args[-1] -match 'install\.sh') { & env "PATH=$root/bin:$env:PATH" sh -c $args[-1] }
    }
    $bad = '0' * 64
    foreach ($case in 'changed', 'missing', 'good') {
        switch ($case) {
            'changed' { Set-Sums $bad $bad }
            'missing' { '' | Set-Content "$served/SHA256SUMS" }
            'good' { Set-Sums (Get-Sum 'compose.yaml') (Get-Sum 'install.sh') }
        }
        $script:calls = @()
        $env:PLAINBOOK_USE = 'docker'
        if ($case -eq 'good') { & $installer } else { Expect-Refusal }
        if ([bool]($script:calls -match 'compose') -ne ($case -eq 'good')) { throw "compose.yaml, $($case): $script:calls" }
        $env:PLAINBOOK_USE = 'wsl'
        if ($case -eq 'good') { & $installer } else { Expect-Refusal }
        if ((Test-Path "$root/ran") -ne ($case -eq 'good')) { throw "install.sh, $case" }
    }
} finally {
    Remove-Item -Recurse -Force $root
}
