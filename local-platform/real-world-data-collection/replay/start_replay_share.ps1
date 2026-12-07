param(
    [string]$ListenAddress = '',
    [ValidateRange(1024,65535)][int]$Port = 18093,
    [string]$SshHost = 'new-dev-01',
    [switch]$LocalLan
)

$ErrorActionPreference = 'Stop'
# The server gateway is the stable sharing entry. The laptop's Wi-Fi address
# only works for routed peers in its LAN and depends on this computer staying on.
# Preserve explicit LAN arguments for existing callers; no arguments use server.
$explicitLan = $LocalLan -or $PSBoundParameters.ContainsKey('ListenAddress') `
    -or $PSBoundParameters.ContainsKey('Port') -or $PSBoundParameters.ContainsKey('SshHost')
if (-not $explicitLan) {
    $deployment = Get-Content -LiteralPath (Join-Path $PSScriptRoot 'replay_share_deployment_20261014.json') -Raw | ConvertFrom-Json
    $shareUrl = $deployment.canonical_url
    try {
        $shareHealth = Invoke-RestMethod -Uri ($shareUrl + 'api/timeline/health') -TimeoutSec 15
    } catch {
        throw "Server sharing entry is unavailable from this network: $shareUrl . Use the company network/VPN used for the QC platform at http://qc.example.invalid:43194/. No laptop URL was substituted. $($_.Exception.Message)"
    }
    if (-not $shareHealth.ok -or -not $shareHealth.read_only -or $shareHealth.annotations_enabled `
        -or $shareHealth.qc_enabled -or $shareHealth.entry -ne 'data.html') {
        throw 'The server sharing entry is not a healthy read-only data platform.'
    }
    Write-Host "Share with colleagues: $shareUrl"
    Write-Host 'Server-hosted company sharing; this computer and its SSH tunnel are not required.'
    Write-Host 'Same mapped server and company egress access as QC on port 43194; no individual IP registration or login.'
    return
}

$pythonPath = (Resolve-Path (Join-Path $PSScriptRoot '..\..\.tmp\vln-replay-tools\Scripts\python.exe')).Path
$proxyPath = Join-Path $PSScriptRoot 'replay_share_proxy.py'
$logDir = Join-Path $PSScriptRoot 'share_runtime'
if (-not (Test-Path -LiteralPath $logDir)) { New-Item -ItemType Directory -Path $logDir | Out-Null }

if (-not $ListenAddress) {
    $candidates = @(Get-NetIPAddress -AddressFamily IPv4 | Where-Object {
        $_.IPAddress -like '10.136.*' -and $_.AddressState -eq 'Preferred'
    })
    if ($candidates.Count -ne 1) { throw 'Connect to the company network, or supply -ListenAddress explicitly.' }
    $ListenAddress = $candidates[0].IPAddress
}
if ($ListenAddress -notmatch '^10\.136\.\d{1,3}\.\d{1,3}$') {
    throw 'Only the verified company PRIVATE_NETWORK_HOST/16 network is enabled.'
}
if (-not (Get-NetIPAddress -IPAddress $ListenAddress -ErrorAction SilentlyContinue)) {
    throw 'The sharing address is not assigned to this computer.'
}

# Keep the original loopback-only SSH tunnel and recorder/QC services untouched.
$upstream = 'http://127.0.0.1:8093/api/timeline/health'
$health = $null
try { $health = Invoke-RestMethod -Uri $upstream -TimeoutSec 5 } catch {}
if (-not $health) {
    if (Get-NetTCPConnection -LocalPort 8093 -State Listen -ErrorAction SilentlyContinue) {
        throw 'Port 8093 is occupied but is not a healthy replay backend. No existing process was stopped.'
    }
    $sshArgs = @('-N','-T','-o','BatchMode=yes','-o','ExitOnForwardFailure=yes',
                 '-o','ServerAliveInterval=30','-o','ServerAliveCountMax=3',
                 '-L','127.0.0.1:8093:127.0.0.1:8095',$SshHost)
    Start-Process -FilePath 'ssh.exe' -ArgumentList $sshArgs -WindowStyle Hidden `
        -RedirectStandardOutput (Join-Path $logDir 'ssh.stdout.log') `
        -RedirectStandardError (Join-Path $logDir 'ssh.stderr.log') | Out-Null
    for ($i = 0; $i -lt 12 -and -not $health; $i++) {
        Start-Sleep -Milliseconds 500
        try { $health = Invoke-RestMethod -Uri $upstream -TimeoutSec 2 } catch {}
    }
}
if (-not $health.ok -or -not $health.read_only -or $health.annotations_enabled `
    -or $health.qc_enabled -or $health.entry -ne 'data.html') {
    throw 'The upstream must be the read-only data.html platform, with QC and annotations disabled.'
}

$ruleName = "VLN-Readonly-Replay-Share-$Port"
$principal = New-Object Security.Principal.WindowsPrincipal([Security.Principal.WindowsIdentity]::GetCurrent())
if (-not $principal.IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)) {
    throw 'Run this script in an Administrator PowerShell to configure the narrow LAN firewall rule.'
}
$rule = Get-NetFirewallRule -Name $ruleName -ErrorAction SilentlyContinue
if ($rule) {
    if ($rule.Description -ne 'VLN company LAN read-only replay gateway') { throw 'Firewall rule name is already owned by another configuration.' }
    $rule | Set-NetFirewallRule -Enabled True -Direction Inbound -Action Allow -Profile Any `
        -Protocol TCP -LocalAddress $ListenAddress -LocalPort $Port -RemoteAddress 'PRIVATE_NETWORK_HOST/16' | Out-Null
} else {
    New-NetFirewallRule -Name $ruleName -DisplayName $ruleName `
        -Description 'VLN company LAN read-only replay gateway' `
        -Enabled True -Direction Inbound -Action Allow -Profile Any -Protocol TCP `
        -LocalAddress $ListenAddress -LocalPort $Port -RemoteAddress 'PRIVATE_NETWORK_HOST/16' | Out-Null
}

$listeners = @(Get-NetTCPConnection -LocalPort $Port -State Listen -ErrorAction SilentlyContinue)
if ($listeners.Count) {
    $pids = @($listeners.OwningProcess | Select-Object -Unique)
    foreach ($proxyPid in $pids) {
        $process = Get-CimInstance Win32_Process -Filter "ProcessId=$proxyPid"
        if ($process.CommandLine -notlike "*$proxyPath*") { throw 'Sharing port is occupied by another process; nothing was stopped.' }
    }
    if (-not ($listeners | Where-Object LocalAddress -eq $ListenAddress)) {
        # DHCP address changed; stop only the owned sharing proxy, never the tunnel/backend.
        foreach ($proxyPid in $pids) { Stop-Process -Id $proxyPid }
        $listeners = @()
    }
}
if (-not $listeners.Count) {
    $proxyArgs = @('-u',('"' + $proxyPath + '"'),'--bind',$ListenAddress,'--port',"$Port",
                   '--upstream-port','8093','--allow-net','PRIVATE_NETWORK_HOST/16')
    Start-Process -FilePath $pythonPath -ArgumentList $proxyArgs -WindowStyle Hidden `
        -RedirectStandardOutput (Join-Path $logDir 'proxy.stdout.log') `
        -RedirectStandardError (Join-Path $logDir 'proxy.stderr.log') | Out-Null
}
$shareUrl = "http://${ListenAddress}:$Port/"
$shareHealth = $null
for ($i = 0; $i -lt 12 -and -not $shareHealth; $i++) {
    Start-Sleep -Milliseconds 500
    try { $shareHealth = Invoke-RestMethod -Uri ($shareUrl + 'api/timeline/health') -TimeoutSec 3 } catch {}
}
if (-not $shareHealth.ok) { throw "Sharing gateway did not become healthy; see $logDir" }
Write-Host "Temporary LAN preview: $shareUrl"
Write-Host 'For colleagues on other company/VPN networks, run this script without arguments for the server sharing URL.'
Write-Host 'Company PRIVATE_NETWORK_HOST/16 only. Keep this computer awake and connected to the company network.'
Write-Host 'If DHCP changes the address, rerun this script and share the new URL.'
