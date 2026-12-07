param(
    [string]$SshHost = 'new-dev-01',
    [ValidateRange(1024,65535)][int]$LocalPort = 8093,
    [ValidateRange(1024,65535)][int]$RemotePort = 8095
)

$ErrorActionPreference = 'Stop'
Write-Host "Data replay: http://127.0.0.1:$LocalPort/"
Write-Host 'Keep this window open. Press Ctrl+C to close only the SSH tunnel.'

& ssh -N -T -o ExitOnForwardFailure=yes -o ServerAliveInterval=30 -o ServerAliveCountMax=3 `
    -L "127.0.0.1:${LocalPort}:127.0.0.1:${RemotePort}" $SshHost

if ($LASTEXITCODE -ne 0) { throw "SSH tunnel exited with code $LASTEXITCODE" }
