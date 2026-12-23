<#
.SYNOPSIS
  Secures the legacy mcp-servers-for-revit add-in (unauthenticated TCP 0.0.0.0:8080).

.DESCRIPTION
  The legacy plugin binds to all interfaces on hardwired port 8080 without auth and
  can execute arbitrary C#. Once you switch to the `revit` MCP bridge facade you do
  not need this legacy plugin at all.

  Default (no params): rename mcp-servers-for-revit.addin -> .disabled (reversible, no admin).
                 Revit must restart to unload an already-loaded listener.
  -BlockFirewall : add an inbound Windows Firewall block for TCP 8080 (needs elevation).
                 Blocks remote LAN access immediately WITHOUT restarting Revit.
  -Restore       : restore the .addin manifest and remove the firewall block rule.
  -Status        : show listener and manifest state.
#>
param(
    [switch]$BlockFirewall,
    [switch]$AlsoDisableAddin,
    [switch]$Restore,
    [switch]$Status
)
$ErrorActionPreference = 'Stop'
$addinDir = Join-Path $env:APPDATA 'Autodesk\Revit\Addins\2027'
$addin = Join-Path $addinDir 'mcp-servers-for-revit.addin'
$disabled = "$addin.disabled"
$ruleName = 'Revit Legacy MCP 8080 Block (revit-automation skill)'

function Show-State {
    Write-Host "Manifest enabled : $(Test-Path $addin)"
    Write-Host "Manifest disabled: $(Test-Path $disabled)"
    $conn = Get-NetTCPConnection -LocalPort 8080 -State Listen -ErrorAction SilentlyContinue
    if ($conn) {
        $conn | Select-Object LocalAddress,LocalPort,OwningProcess | Format-Table -AutoSize
    } else {
        Write-Host "No TCP listener on port 8080."
    }
    $rule = Get-NetFirewallRule -DisplayName $ruleName -ErrorAction SilentlyContinue
    Write-Host "Firewall block rule present: $([bool]$rule)"
}

if ($Status) { Show-State; return }

if ($Restore) {
    if ((Test-Path $disabled) -and -not (Test-Path $addin)) {
        Rename-Item -LiteralPath $disabled -NewName (Split-Path $addin -Leaf)
        Write-Host "Restored $addin (restart Revit to load the plugin)"
    }
    Remove-NetFirewallRule -DisplayName $ruleName -ErrorAction SilentlyContinue
    Show-State
    return
}

if ($BlockFirewall) {
    $existing = Get-NetFirewallRule -DisplayName $ruleName -ErrorAction SilentlyContinue
    if (-not $existing) {
        New-NetFirewallRule -DisplayName $ruleName -Direction Inbound -Action Block `
            -Protocol TCP -LocalPort 8080 -Profile Any | Out-Null
        Write-Host "Created firewall block rule: $ruleName"
    } else {
        Write-Host "Firewall block rule already exists."
    }
}

if (-not $BlockFirewall -or $AlsoDisableAddin) {
    if (Test-Path $addin) {
        Rename-Item -LiteralPath $addin -NewName (Split-Path $disabled -Leaf)
        Write-Host "Disabled legacy add-in manifest -> $disabled"
    }
    Write-Host "NOTE: A running Revit process keeps port 8080 open until Revit restarts."
    Write-Host "      Use -BlockFirewall from an elevated PowerShell to block remote access immediately."
}
Show-State
