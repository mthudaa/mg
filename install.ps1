# Docker Desktop runs the Linux toolchain inside the selected WSL2 distribution.
[CmdletBinding()]
param(
    [Parameter(Position=0)]
    [ValidateSet('docker')]
    [string]$ProfileName = 'docker',
    [string]$Distro = $env:MG_WSL_DISTRO,
    [switch]$Check,
    [switch]$Uninstall
)
$ErrorActionPreference = 'Stop'
if ($Check -and $Uninstall) { throw 'Choose either -Check or -Uninstall.' }
if (-not (Get-Command wsl.exe -CommandType Application -ErrorAction SilentlyContinue)) {
    throw 'Install WSL2 with a Linux distribution and enable Docker Desktop WSL integration.'
}
$distribution = @()
if ($Distro) { $distribution = @('--distribution', $Distro) }
$kernel = wsl.exe @distribution --exec uname -r
if ($LASTEXITCODE -ne 0 -or $kernel -notmatch 'microsoft.*(standard|WSL2)') {
    throw 'Select a WSL2 distribution with -Distro. Check the version with wsl.exe --list --verbose.'
}
$root = wsl.exe @distribution --exec wslpath -u ($PSScriptRoot.Replace('\', '/'))
if ($LASTEXITCODE -ne 0 -or $root -notlike '/*') {
    throw 'Open the checkout on a drive accessible from WSL2 or run ./install.sh docker in WSL2.'
}
$flags = @()
if ($Check) { $flags = @('--check') }
if ($Uninstall) { $flags = @('--uninstall') }
wsl.exe @distribution --exec bash "$root/install.sh" docker @flags
if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
if (-not $Uninstall) {
    $env:MG_WSL_DISTRO = $Distro
    $bin = Join-Path $PSScriptRoot 'scripts/windows'
    $sep = [IO.Path]::PathSeparator
    if (($env:PATH -split $sep) -notcontains $bin) {
        $env:PATH = "$bin$sep$env:PATH"
    }
    Write-Host 'MG is available in this PowerShell session. Run mg doctor.'
}
