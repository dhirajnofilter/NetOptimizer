<#
.SYNOPSIS
    NetOptimizer read-only system collector. Prints a single JSON document.
.DESCRIPTION
    Uses cmdlets (not localized text parsing) wherever possible so the result is the
    same on any Windows language. Never changes anything. Works without admin rights
    (a few fields are simply empty when not elevated).
#>
[CmdletBinding()]
param([string]$Services = "", [switch]$Legacy)

$ErrorActionPreference = 'SilentlyContinue'
$ProgressPreference = 'SilentlyContinue'
try { [Console]::OutputEncoding = New-Object System.Text.UTF8Encoding $false } catch {}

$errors = New-Object System.Collections.ArrayList
function Add-Err([string]$where, $err) { [void]$errors.Add(("{0}: {1}" -f $where, $err)) }

$physical = @{}
try {
    foreach ($p in @(Get-NetAdapter -Physical -ErrorAction Stop)) { $physical[([string]$p.InterfaceGuid).ToUpper()] = $true }
} catch { Add-Err 'physical' $_ }

$routes = @()
try { $routes = @(Get-NetRoute -AddressFamily IPv4 -DestinationPrefix '0.0.0.0/0' -ErrorAction Stop) } catch { Add-Err 'routes' $_ }
# Bulk queries once, then index in memory (much faster than per-adapter calls).
$allIf = @(Get-NetIPInterface -AddressFamily IPv4 -ErrorAction SilentlyContinue)
$allAddr = @(Get-NetIPAddress -AddressFamily IPv4 -ErrorAction SilentlyContinue)
$allDns = @(Get-DnsClientServerAddress -AddressFamily IPv4 -ErrorAction SilentlyContinue)

$adapters = New-Object System.Collections.ArrayList
foreach ($a in @(Get-NetAdapter -ErrorAction SilentlyContinue)) {
    try {
        $guid = ([string]$a.InterfaceGuid).ToUpper()
        $idx = [int]$a.ifIndex
        $isPhys = $physical.ContainsKey($guid)
        $ipif = $allIf | Where-Object { $_.InterfaceIndex -eq $idx } | Select-Object -First 1
        $addrs = @($allAddr | Where-Object { $_.InterfaceIndex -eq $idx } | ForEach-Object {
            [ordered]@{ ip = [string]$_.IPAddress; prefix = [int]$_.PrefixLength }
        })
        $dnsSrv = @(($allDns | Where-Object { $_.InterfaceIndex -eq $idx } | Select-Object -First 1).ServerAddresses | ForEach-Object { [string]$_ })
        $rt = @($routes | Where-Object { $_.ifIndex -eq $idx } | Sort-Object RouteMetric)
        $gw = $null
        $rmetric = $null
        if ($rt.Count -gt 0) { $gw = [string]$rt[0].NextHop; $rmetric = [int]$rt[0].RouteMetric }

        $adv = @()
        $binds = [ordered]@{}
        if ($isPhys) {
            $adv = @(Get-NetAdapterAdvancedProperty -Name $a.Name -ErrorAction SilentlyContinue | ForEach-Object {
                [ordered]@{
                    kw            = [string]$_.RegistryKeyword
                    name          = [string]$_.DisplayName
                    value         = ((@($_.RegistryValue) | ForEach-Object { [string]$_ }) -join ',')
                    display       = [string]$_.DisplayValue
                    valid_values  = @($_.ValidRegistryValues | ForEach-Object { [string]$_ })
                    valid_display = @($_.ValidDisplayValues | ForEach-Object { [string]$_ })
                }
            })
            foreach ($b in @(Get-NetAdapterBinding -Name $a.Name -ErrorAction SilentlyContinue)) {
                $binds[[string]$b.ComponentID] = [bool]$b.Enabled
            }
        }

        $mtu = $null; $metric = $null; $autoMetric = $null; $dhcp = $null; $connected = $null
        if ($ipif) {
            $mtu = [int]$ipif.NlMtu
            $metric = [int]$ipif.InterfaceMetric
            $autoMetric = ([string]$ipif.AutomaticMetric -eq 'Enabled')
            $dhcp = ([string]$ipif.Dhcp -eq 'Enabled')
            $connected = ([string]$ipif.ConnectionState -eq 'Connected')
        }

        [void]$adapters.Add([ordered]@{
            name            = [string]$a.Name
            index           = $idx
            guid            = $guid
            description     = [string]$a.InterfaceDescription
            status          = [string]$a.Status
            media           = [string]$a.PhysicalMediaType
            ndis_medium     = [int]$a.NdisPhysicalMedium
            physical        = $isPhys
            link_speed      = [string]$a.LinkSpeed
            rx_bps          = [double]$a.ReceiveLinkSpeed
            tx_bps          = [double]$a.TransmitLinkSpeed
            mac             = [string]$a.MacAddress
            pnp_id          = [string]$a.PnPDeviceID
            driver_provider = [string]$a.DriverProvider
            driver_version  = [string]$a.DriverVersion
            driver_date     = [string]$a.DriverDate
            mtu             = $mtu
            metric          = $metric
            auto_metric     = $autoMetric
            dhcp            = $dhcp
            connected       = $connected
            addresses       = $addrs
            dns             = $dnsSrv
            gateway         = $gw
            route_metric    = $rmetric
            advanced        = $adv
            bindings        = $binds
        })
    } catch { Add-Err ("adapter " + $a.Name) $_ }
}

$qos = @()
try {
    $qos = @(Get-NetQosPolicy -ErrorAction Stop | ForEach-Object {
        [ordered]@{
            name    = [string]$_.Name
            app     = [string]$_.AppPathNameMatchCondition
            proto   = [string]$_.IPProtocolMatchCondition
            dscp    = [int]$_.DSCPAction
            profile = [string]$_.NetworkProfile
        }
    })
} catch { Add-Err 'qos' $_ }

$teredo = $null
try { $t = Get-NetTeredoConfiguration -ErrorAction Stop | Select-Object -First 1; if ($t) { $teredo = [string]$t.Type } } catch { Add-Err 'teredo' $_ }

$offload = [ordered]@{}
try {
    $o = Get-NetOffloadGlobalSetting -ErrorAction Stop
    foreach ($n in @('ReceiveSideScaling', 'ReceiveSegmentCoalescing', 'Chimney', 'TaskOffload', 'PacketCoalescingFilter')) {
        $offload[$n] = [string]$o.$n
    }
} catch { Add-Err 'offload' $_ }

$tcp = [ordered]@{ congestion = $null; autotuning = $null }
try {
    $ts = Get-NetTCPSetting -SettingName Internet -ErrorAction Stop
    $tcp.congestion = [string]$ts.CongestionProvider
    $tcp.autotuning = [string]$ts.AutoTuningLevelLocal
} catch { Add-Err 'tcp' $_ }

$uro = $null
$uso = $null
try {
    $udpRaw = (netsh int udp show global 2>$null) -join "`n"
    if ($udpRaw -match '(?im)Receive Offload State\s*:\s*(\w+)') { $uro = $Matches[1].ToLower() }
    if ($udpRaw -match '(?im)Send Offload State\s*:\s*(\w+)') { $uso = $Matches[1].ToLower() }
} catch { Add-Err 'udp' $_ }

$svc = [ordered]@{}
foreach ($n in ($Services -split '\|')) {
    if (-not $n) { continue }
    $s = Get-Service -Name $n -ErrorAction SilentlyContinue
    if ($s) {
        $svc[$n] = [ordered]@{ status = [string]$s.Status; start_type = [string]$s.StartType; display = [string]$s.DisplayName }
    }
}

$fwLegacy = $null
if ($Legacy) {
    try { $fwLegacy = @(Get-NetFirewallRule -DisplayName 'ValorantOpt_*' -ErrorAction SilentlyContinue).Count } catch {}
}

$os = Get-CimInstance Win32_OperatingSystem -ErrorAction SilentlyContinue
$cs = Get-CimInstance Win32_ComputerSystem -ErrorAction SilentlyContinue

$out = [ordered]@{
    ok                    = $true
    ps_version            = [string]$PSVersionTable.PSVersion
    os                    = [ordered]@{ caption = [string]$os.Caption; version = [string]$os.Version; build = [string]$os.BuildNumber }
    machine               = [ordered]@{ manufacturer = [string]$cs.Manufacturer; model = [string]$cs.Model }
    adapters              = $adapters
    qos                   = $qos
    teredo                = $teredo
    offload               = $offload
    udp                   = [ordered]@{ uro = $uro; uso = $uso }
    tcp                   = $tcp
    services              = $svc
    legacy_firewall_rules = $fwLegacy
    errors                = $errors
}
$out | ConvertTo-Json -Depth 8 -Compress
