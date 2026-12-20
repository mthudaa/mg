# Pass arguments directly, without constructing a shell command from project input.
$ErrorActionPreference = 'Stop'
$distribution = @()
if ($env:MG_WSL_DISTRO) { $distribution = @('--distribution', $env:MG_WSL_DISTRO) }
$linuxHome = wsl.exe @distribution --exec printenv HOME
if ($LASTEXITCODE -ne 0 -or $linuxHome -notlike '/*') {
    throw 'Unable to find the WSL2 home directory. Run .\install.ps1 docker -Distro <name>.'
}
wsl.exe @distribution --exec "$linuxHome/.mg/docker/bin/mg" @args
exit $LASTEXITCODE
