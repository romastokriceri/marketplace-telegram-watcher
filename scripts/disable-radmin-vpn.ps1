#Requires -RunAsAdministrator
# Fully drop Radmin VPN for gaming (tray close is not enough)
$ErrorActionPreference = "Continue"

Write-Host "=== BEFORE ===" -ForegroundColor Cyan
Get-NetAdapter -Name 'Radmin VPN', 'Wi-Fi' -ErrorAction SilentlyContinue |
  Format-Table Name, Status, AdminStatus, LinkSpeed -AutoSize
Get-Service RvControlSvc -ErrorAction SilentlyContinue |
  Format-Table Name, Status, StartType -AutoSize

Get-Process -Name Radmin, RvRvpnGui, RvGuiStarter, RvFwHelper -ErrorAction SilentlyContinue |
  ForEach-Object {
    Stop-Process -Id $_.Id -Force
    Write-Host "Killed $($_.Name)" -ForegroundColor Green
  }

Stop-Service -Name RvControlSvc -Force -ErrorAction SilentlyContinue
if ((Get-Service RvControlSvc -ErrorAction SilentlyContinue).Status -eq 'Stopped') {
  Write-Host "RvControlSvc -> Stopped" -ForegroundColor Green
} else {
  Write-Host "RvControlSvc still running" -ForegroundColor Yellow
}

$adapter = Get-NetAdapter -Name 'Radmin VPN' -ErrorAction SilentlyContinue
if ($adapter) {
  Disable-NetAdapter -Name 'Radmin VPN' -Confirm:$false
  Write-Host "Radmin VPN adapter -> Disabled" -ForegroundColor Green
} else {
  Write-Host "Radmin VPN adapter not found" -ForegroundColor Yellow
}

Start-Sleep -Seconds 2
Write-Host "=== AFTER ===" -ForegroundColor Cyan
Get-NetAdapter -Name 'Radmin VPN', 'Wi-Fi' -ErrorAction SilentlyContinue |
  Format-Table Name, Status, AdminStatus, LinkSpeed -AutoSize
Get-NetIPAddress -AddressFamily IPv4 -ErrorAction SilentlyContinue |
  Where-Object { $_.IPAddress -notlike '127.*' } |
  Format-Table InterfaceAlias, IPAddress -AutoSize
Get-NetRoute -DestinationPrefix '0.0.0.0/0' -ErrorAction SilentlyContinue |
  Format-Table InterfaceAlias, NextHop, RouteMetric, InterfaceMetric -AutoSize
Get-Service RvControlSvc -ErrorAction SilentlyContinue |
  Format-Table Name, Status, StartType -AutoSize

Write-Host "DONE. For CS2 Radmin should be Disabled/Disconnected." -ForegroundColor Yellow
Write-Host "To bring it back later: Enable-NetAdapter 'Radmin VPN'; Start-Service RvControlSvc" -ForegroundColor Yellow
Pause
