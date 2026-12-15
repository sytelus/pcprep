#requires -Version 5.1
#requires -RunAsAdministrator
<#
.SYNOPSIS
Enable inbound Windows RDP for selected Tailscale IPv4 peers only.
.DESCRIPTION
Run locally in elevated 64-bit Windows PowerShell on Windows 11 Pro or Enterprise.
Default Preview lists visible peers. Supply client IPs, not this PC's IP.
  .\enable_tailscale_rdp.ps1
  .\enable_tailscale_rdp.ps1 Apply -ClientIP 100.80.1.2,100.80.1.3
  .\enable_tailscale_rdp.ps1 Verify
  .\enable_tailscale_rdp.ps1 Rollback

Requires an initially disabled host, NLA, TLS and default-deny Windows Firewall.
Keeps existing logon rights, passwords, firewall rules and service startup type.
Blocks UDP 3389 and IPv6 RDP. Use the displayed IPv4 address in Windows App.
A normal Apply error triggers rollback. After power loss or interruption run
Rollback locally. To change peers, roll back and reapply. Do not toggle RDP
in Settings afterwards. Verify checks local state, not a remote login.
Test from an approved client, then check that access to the LAN address fails.
No router forwarding is needed. Recheck after device replacement or policy changes.
#>
[CmdletBinding()]
param(
    [Parameter(Position=0)]
    [ValidateSet('Preview','Apply','Verify','Rollback')]
    [string]$Mode = 'Preview',
    [string[]]$ClientIP
)
Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'
$stateKey = 'HKLM:\SOFTWARE\PCPrep\TailscaleRdpV1'
$terminal = 'HKLM:\SYSTEM\CurrentControlSet\Control\Terminal Server'
$prefix = 'PCPrep-TSRDP-v1-'
$suffixes = 'UDP','OtherLocal','OtherPeer','Allow'
$namespace = 'root/cimv2/TerminalServices'

function Assert-True($Condition, [string]$Message) {
    if (!$Condition) { throw $Message }
}

function Get-RdpSetting {
    Get-CimInstance -Namespace $namespace -ClassName Win32_TerminalServiceSetting
}

function Set-RdpAccess([uint32]$Value) {
    # Never request the broad Windows firewall exception.
    $result = Invoke-CimMethod -InputObject (Get-RdpSetting) -MethodName SetAllowTSConnections -Arguments @{
        AllowTSConnections = $Value
        ModifyFirewallException = [uint32]0
    }
    Assert-True ($result.ReturnValue -eq 0) "RDP provider error $($result.ReturnValue)"
}

function Get-IPv4Number([string]$Address) {
    $ip = [ipaddress]::Parse($Address)
    Assert-True ($ip.AddressFamily -eq 'InterNetwork' -and $Address -eq $ip.ToString()) "Invalid IPv4: $Address"
    $bytes = $ip.GetAddressBytes()
    [array]::Reverse($bytes)
    [long][BitConverter]::ToUInt32($bytes,0)
}

function Format-IPv4([long]$Number) {
    $bytes = [BitConverter]::GetBytes([uint32]$Number)
    [array]::Reverse($bytes)
    [ipaddress]::new($bytes).ToString()
}

function Get-ExcludedRanges([string[]]$Addresses) {
    # Explicit blocks take precedence over ordinary broader allow rules.
    # Split around each approved address; no subnet-wide allow.
    $numbers = @($Addresses | ForEach-Object { Get-IPv4Number $_ } | Sort-Object -Unique)
    Assert-True ($numbers.Count -gt 0) 'Empty address list.'
    [long]$start = 0
    foreach ($n in $numbers) {
        Assert-True ($n -ge 1681915904 -and $n -le 1686110207) 'Expected a Tailscale IPv4 address (100.64.0.0/10).'
        if ($start -lt $n-1) { "$(Format-IPv4 $start)-$(Format-IPv4 ($n-1))" }
        elseif ($start -eq $n-1) { Format-IPv4 $start }
        $start = $n+1
    }
    "$(Format-IPv4 $start)-255.255.255.255"
    '::/1'
    '8000::/1'
}

function Get-Tailnet {
    $exe = Join-Path $env:ProgramFiles 'Tailscale\tailscale.exe'
    $raw = & $exe status --json
    Assert-True ($LASTEXITCODE -eq 0) 'Tailscale status failed.'
    $ts = ($raw -join [Environment]::NewLine) | ConvertFrom-Json
    Assert-True ($ts.BackendState -eq 'Running' -and $ts.Self.Online) 'Connect Tailscale first.'
    $local = @($ts.Self.TailscaleIPs | Where-Object { $_ -like '100.*' })
    Assert-True ($local.Count -eq 1) 'Expected one Tailscale IPv4 address.'
    $nic = @(Get-NetIPAddress -AddressFamily IPv4 -IPAddress $local[0] -AddressState Preferred)
    Assert-True ($nic.Count -eq 1 -and $nic[0].InterfaceAlias -eq 'Tailscale') 'Unexpected Tailscale interface.'
    $peers = @(foreach ($entry in $ts.Peer.PSObject.Properties) {
        $peer = $entry.Value
        foreach ($address in $peer.TailscaleIPs) {
            if ($address -like '100.*') {
                [pscustomobject]@{HostName=$peer.HostName; IPv4=$address; Online=$peer.Online; ID=$peer.ID}
            }
        }
    })
    [pscustomobject]@{Address=$local[0]; Peers=$peers}
}

function Assert-HostPolicy {
    Assert-True ([Environment]::Is64BitProcess) 'Use 64-bit PowerShell.'
    $edition = (Get-ItemProperty 'HKLM:\SOFTWARE\Microsoft\Windows NT\CurrentVersion').EditionID
    Assert-True ($edition -match '^(Professional|Enterprise|Education)') "Unsupported edition: $edition"
    $config = Get-ItemProperty "$terminal\WinStations\RDP-Tcp"
    Assert-True ($config.PortNumber -eq 3389 -and $config.UserAuthentication -eq 1 -and $config.SecurityLayer -eq 2) 'Requires port 3389, NLA and TLS.'
    $policy = Get-ItemProperty 'HKLM:\SOFTWARE\Policies\Microsoft\Windows NT\Terminal Services' -ErrorAction SilentlyContinue
    if ($policy) {
        foreach ($field in 'fDenyTSConnections','SecurityLayer','UserAuthentication') {
            Assert-True ($field -notin $policy.PSObject.Properties.Name) "Managed RDP policy: $field"
        }
    }
    Assert-True ((Get-Service MpsSvc).Status -eq 'Running') 'Windows Firewall stopped.'
    $fw = New-Object -ComObject HNetCfg.FwPolicy2
    foreach ($p in 1,2,4) {
        Assert-True ($fw.FirewallEnabled($p) -and $fw.DefaultInboundAction($p) -eq 0 -and !$fw.BlockAllInboundTraffic($p)) "Firewall profile $p must be enabled, default block, exceptions allowed."
        Assert-True (@($fw.ExcludedInterfaces($p) | Where-Object { $_ }).Count -eq 0) "Excluded firewall interfaces on profile $p."
    }
    $weak = @(Get-NetIPInterface -AddressFamily IPv4 | Where-Object { $_.WeakHostReceive -eq 'Enabled' -and $_.InterfaceIndex -ne 1 })
    Assert-True (!$weak.Count) 'Weak host receive enabled. Review network configuration first.'
}

function Get-RulePlan($State) {
    $clients = @($State.Clients | ForEach-Object { $_.IPv4 })
    $plan = [ordered]@{
        UDP = @{Protocol='UDP'; Action='Block'}
        OtherLocal = @{Protocol='TCP'; Action='Block'; LocalAddress=@(Get-ExcludedRanges @($State.Address))}
        OtherPeer = @{Protocol='TCP'; Action='Block'; RemoteAddress=@(Get-ExcludedRanges $clients)}
        Allow = @{Protocol='TCP'; Action='Allow'; LocalAddress=$State.Address; RemoteAddress=$clients; InterfaceAlias='Tailscale'; Service='TermService'}
    }
    $plan
}

function Assert-Addresses($Actual,$Expected) {
    $a = @($Actual | ForEach-Object { $_ -replace '/32$','' } | Sort-Object)
    $b = @($Expected | Sort-Object)
    Assert-True (($a -join ',') -eq ($b -join ',')) "Unexpected firewall scope: $a (expected $b)"
}

function Assert-Rules($Plan) {
    foreach ($key in $Plan.Keys) {
        $spec = $Plan[$key]
        $r = Get-NetFirewallRule -PolicyStore ActiveStore -Name "$prefix$key"
        Assert-True ($r.Enabled -eq 'True' -and $r.Direction -eq 'Inbound' -and $r.Profile -eq 'Any' -and $r.Action -eq $spec.Action -and $r.PrimaryStatus -eq 'OK') "Inactive or altered rule: $key"
        $ports = $r | Get-NetFirewallPortFilter
        Assert-True ($ports.Protocol -eq $spec.Protocol -and ($ports.LocalPort -join ',') -eq '3389' -and ($ports.RemotePort -join ',') -eq 'Any') "Port mismatch: $key"
        $scope = $r | Get-NetFirewallAddressFilter
        foreach ($field in 'LocalAddress','RemoteAddress') {
            $expected = 'Any'
            if ($spec.ContainsKey($field)) { $expected = $spec[$field] }
            Assert-Addresses $scope.$field $expected
        }
        $alias = ($r | Get-NetFirewallInterfaceFilter).InterfaceAlias
        $service = ($r | Get-NetFirewallServiceFilter).Service
        if ($key -eq 'Allow') {
            Assert-True (($alias -join ',') -eq 'Tailscale' -and $service -eq 'TermService') 'Allow scope changed.'
        } else {
            Assert-True (($alias -join ',') -eq 'Any' -and $service -eq 'Any') "Block scope changed: $key"
        }
    }
}

function Test-Listener {
    $listeners = @([Net.NetworkInformation.IPGlobalProperties]::GetIPGlobalProperties().GetActiveTcpListeners() | Where-Object { $_.Port -eq 3389 })
    return ($listeners.Count -gt 0)
}

function Assert-Deployment($State) {
    Assert-HostPolicy
    $current = Get-Tailnet
    Assert-True ($current.Address -eq $State.Address) 'Host Tailscale IP changed.'
    foreach ($client in $State.Clients) {
        $match = @($current.Peers | Where-Object { $_.ID -eq $client.ID -and $_.IPv4 -eq $client.IPv4 })
        Assert-True ($match.Count -eq 1) "Peer changed or removed: $($client.IPv4)"
    }
    Assert-Rules (Get-RulePlan $State)
    Assert-True ((Get-RdpSetting).AllowTSConnections -eq 1) 'RDP is disabled.'
    $security = Get-CimInstance -Namespace $namespace -ClassName Win32_TSGeneralSetting -Filter "TerminalName='RDP-tcp'"
    Assert-True ($security.UserAuthenticationRequired -eq 1 -and $security.SecurityLayer -eq 2) 'Effective NLA or TLS policy changed.'
    $svc = Get-CimInstance Win32_Service -Filter "Name='TermService'"
    $tcp = @(Get-NetTCPConnection -LocalPort 3389 -State Listen | Where-Object {
        $_.OwningProcess -eq $svc.ProcessId -and $_.LocalAddress -in @('0.0.0.0',$State.Address)
    })
    Assert-True ($svc.State -eq 'Running' -and $tcp.Count -gt 0) 'No IPv4 listener owned by TermService.'
    Write-Host "Local checks passed. Connect to $($State.Address) from $($State.Clients.IPv4 -join ', ')."
    Write-Host 'Test a real sign-in and confirm the LAN address is blocked.'
}

function Undo-Deployment($State) {
    # Revoke access first. Never tear down protective blocks with a live listener.
    $names = $suffixes | ForEach-Object { "$prefix$_" }
    $owned = @(Get-NetFirewallRule -PolicyStore PersistentStore | Where-Object { $_.Name -in $names })
    $owned | Where-Object { $_.Name -eq ($prefix + 'Allow') } | Remove-NetFirewallRule
    if ((Get-RdpSetting).AllowTSConnections -ne 0) { Set-RdpAccess 0 }
    if ($State.WasStopped -and (Get-Service TermService).Status -ne 'Stopped') {
        Stop-Service TermService
    }
    Assert-True ((Get-ItemProperty $terminal).fDenyTSConnections -eq 1 -and !(Test-Listener)) 'RDP shutdown incomplete. Keeping blocks. Retry Rollback locally.'
    $owned | Where-Object { $_.Name -ne ($prefix + 'Allow') } | Remove-NetFirewallRule
    $left = @(Get-NetFirewallRule -PolicyStore PersistentStore | Where-Object { $_.Name -like "$prefix*" })
    Assert-True (!$left.Count) 'Firewall cleanup incomplete. Retry Rollback.'
    Remove-Item -LiteralPath $stateKey
    Write-Host 'Rollback complete. RDP disabled and script rules removed.'
}

function Invoke-Setup {
    if ($Mode -in 'Rollback','Verify') {
        Assert-True (Test-Path $stateKey) 'No saved deployment on this PC.'
        $saved = (Get-ItemProperty $stateKey).Snapshot | ConvertFrom-Json
        if ($Mode -eq 'Rollback') { Undo-Deployment $saved }
        else { Assert-Deployment $saved }
        return
    }
    $network = Get-Tailnet
    Write-Host "This PC: $($network.Address). Visible Tailscale peers:"
    $network.Peers | Format-Table HostName,IPv4,Online -AutoSize | Out-Host
    Assert-True (!(Test-Path $stateKey)) 'Already installed or interrupted. Use Verify or Rollback.'
    Assert-HostPolicy
    Assert-True ((Get-ItemProperty $terminal).fDenyTSConnections -eq 1 -and (Get-RdpSetting).AllowTSConnections -eq 0 -and !(Test-Listener)) 'Requires initially disabled RDP and unused TCP 3389.'
    $svc = Get-Service TermService
    Assert-True ($svc.StartType -ne 'Disabled' -and $svc.Status -in 'Running','Stopped') 'Unexpected TermService state.'
    foreach ($store in 'ActiveStore','PersistentStore') {
        $existing = @(Get-NetFirewallRule -PolicyStore $store | Where-Object { $_.Name -like "$prefix*" })
        Assert-True (!$existing.Count) 'Firewall name collision. No changes made.'
    }
    if (!$ClientIP -and $Mode -eq 'Preview') {
        Write-Host 'Preflight passed. Select client IPv4 addresses with -ClientIP.'
        return
    }
    Assert-True ([bool]$ClientIP) 'Apply requires -ClientIP.'
    $clients = @(foreach ($ip in ($ClientIP | Sort-Object -Unique)) {
        $peer = @($network.Peers | Where-Object { $_.IPv4 -eq $ip })
        Assert-True ($peer.Count -eq 1 -and $ip -ne $network.Address) "Unknown client: $ip"
        $peer[0]
    })
    $snapshot = [pscustomobject]@{Address=$network.Address; Clients=$clients; WasStopped=($svc.Status -eq 'Stopped')}
    $plan = Get-RulePlan $snapshot
    Write-Host "Permit TCP 3389 over Tailscale only from $($clients.IPv4 -join ', '). Block UDP 3389 and other addresses."
    if ($Mode -eq 'Preview') { return }

    New-Item -Path $stateKey | Out-Null
    try {
        New-ItemProperty -Path $stateKey -Name Snapshot -PropertyType String -Value ($snapshot | ConvertTo-Json -Depth 5 -Compress) | Out-Null
        foreach ($key in $plan.Keys) {
            $spec = $plan[$key]
            New-NetFirewallRule -Name "$prefix$key" -DisplayName "$prefix$key" -PolicyStore PersistentStore -Direction Inbound -LocalPort 3389 -Profile Any -Enabled True @spec | Out-Null
        }
        Assert-Rules $plan
        Set-RdpAccess 1
        Start-Service TermService
        for ($i=0; $i -lt 30 -and !(Test-Listener); $i++) { Start-Sleep -Seconds 1 }
        Assert-Deployment $snapshot
    } catch {
        $problem = $_.Exception.Message
        Write-Warning "Apply failed: $problem. Restoring disabled state."
        try { Undo-Deployment $snapshot }
        catch { throw "Apply failed: $problem. Rollback incomplete: $_. Retry Rollback locally." }
        throw $problem
    }
}

if ($env:SESSIONNAME -like 'RDP-*' -and $Mode -in 'Apply','Rollback') {
    throw 'Use the local console for changes.'
}
$mutex = [Threading.Mutex]::new($false,'Global\PCPrep-TailscaleRdp-v1')
$locked = $false
try {
    try { $locked = $mutex.WaitOne(0) }
    catch [Threading.AbandonedMutexException] { $locked = $true }
    Assert-True $locked 'Another instance is running.'
    Invoke-Setup
} finally {
    if ($locked) { $mutex.ReleaseMutex() }
    $mutex.Dispose()
}
