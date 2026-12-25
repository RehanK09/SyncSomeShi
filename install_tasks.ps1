# Creates two Task Scheduler tasks (current user, no admin needed):
#   1. START  when this PC connects to your phone's hotspot (WLAN event 8001 + SSID filter)
#   2. STOP   when it disconnects from it (WLAN event 8003)
# Usage:   powershell -ExecutionPolicy Bypass -File install_tasks.ps1            (SSID from config.json)
#          powershell -ExecutionPolicy Bypass -File install_tasks.ps1 -Ssid MyPhoneHotspot
#          powershell -ExecutionPolicy Bypass -File install_tasks.ps1 -Remove
param([string]$Ssid, [switch]$Remove)

$ErrorActionPreference = 'Stop'
$root = Split-Path -Parent $MyInvocation.MyCommand.Path
$names = @('SyncSomeShi - start on hotspot', 'SyncSomeShi - stop on disconnect')

if ($Remove) {
    foreach ($n in $names) { Unregister-ScheduledTask -TaskName $n -Confirm:$false -ErrorAction SilentlyContinue }
    Write-Host 'Tasks removed.'
    return
}

if (-not $Ssid) {
    try { $Ssid = (Get-Content (Join-Path $root 'config.json') -Raw | ConvertFrom-Json).wifi_ssid } catch {}
}
if (-not $Ssid) { $Ssid = 'MyPhoneHotspot' }
if ($Ssid -match "['`"<>&]") { throw "SSID contains a character this script can't put in an event filter: $Ssid" }

$pyw = (Get-Command pythonw.exe -ErrorAction SilentlyContinue | Select-Object -First 1).Source
if (-not $pyw) { throw 'pythonw.exe not found. Install Python (tick "Add to PATH") and run this again.' }
$script = Join-Path $root 'SyncSomeShi.pyw'
if (-not (Test-Path $script)) { throw "Not found: $script" }

function New-TaskXml([int]$eventId, [string]$flag, [string]$desc) {
    $q = "<QueryList><Query Id=`"0`" Path=`"Microsoft-Windows-WLAN-AutoConfig/Operational`"><Select Path=`"Microsoft-Windows-WLAN-AutoConfig/Operational`">" +
         "*[System[Provider[@Name='Microsoft-Windows-WLAN-AutoConfig'] and (EventID=$eventId)]] and " +
         "*[EventData[Data[@Name='SSID']='$Ssid' or Data[@Name='ProfileName']='$Ssid']]" +
         "</Select></Query></QueryList>"
    $esc = { param($s) [System.Security.SecurityElement]::Escape($s) }
    @"
<?xml version="1.0" encoding="UTF-16"?>
<Task version="1.4" xmlns="http://schemas.microsoft.com/windows/2004/02/mit/task">
  <RegistrationInfo><Description>$(& $esc $desc)</Description></RegistrationInfo>
  <Triggers>
    <EventTrigger>
      <Enabled>true</Enabled>
      <Subscription>$(& $esc $q)</Subscription>
    </EventTrigger>
  </Triggers>
  <Principals>
    <Principal id="Author"><LogonType>InteractiveToken</LogonType><RunLevel>LeastPrivilege</RunLevel></Principal>
  </Principals>
  <Settings>
    <MultipleInstancesPolicy>Parallel</MultipleInstancesPolicy>
    <DisallowStartIfOnBatteries>false</DisallowStartIfOnBatteries>
    <StopIfGoingOnBatteries>false</StopIfGoingOnBatteries>
    <ExecutionTimeLimit>PT0S</ExecutionTimeLimit>
    <AllowStartOnDemand>true</AllowStartOnDemand>
    <Enabled>true</Enabled>
  </Settings>
  <Actions Context="Author">
    <Exec>
      <Command>$(& $esc $pyw)</Command>
      <Arguments>$(& $esc ('"' + $script + '" ' + $flag))</Arguments>
      <WorkingDirectory>$(& $esc $root)</WorkingDirectory>
    </Exec>
  </Actions>
</Task>
"@
}

Register-ScheduledTask -TaskName $names[0] -Force -Xml (New-TaskXml 8001 '--start' "Start SyncSomeShi when connected to '$Ssid'") | Out-Null
Register-ScheduledTask -TaskName $names[1] -Force -Xml (New-TaskXml 8003 '--stop'  "Stop SyncSomeShi when disconnected from '$Ssid'") | Out-Null

Write-Host "Done. Tasks created for Wi-Fi '$Ssid':"
$names | ForEach-Object { Write-Host "  - $_" }
Write-Host 'Test: disconnect and reconnect to the hotspot, or run:  Start-ScheduledTask -TaskName "SyncSomeShi - start on hotspot"'
