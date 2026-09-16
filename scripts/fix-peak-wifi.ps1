#Requires -RunAsAdministrator
# Fix PEAK / Wi-Fi timeouts: Selective Suspend, Radmin metric, USB/WiFi power
$ErrorActionPreference = "Stop"
Write-Host "=== BEFORE ===" -ForegroundColor Cyan
Get-NetAdapterAdvancedProperty -Name 'Wi-Fi' |
  Where-Object { $_.DisplayName -match 'Selective|Suspend|Buffer' } |
  Format-Table DisplayName, DisplayValue -AutoSize
Get-NetIPInterface -InterfaceAlias 'Radmin VPN', 'Wi-Fi' -AddressFamily IPv4 -ErrorAction SilentlyContinue |
  Format-Table InterfaceAlias, InterfaceMetric, NlMtu -AutoSize

Set-NetAdapterAdvancedProperty -Name 'Wi-Fi' -DisplayName 'Selective Suspend' -DisplayValue 'Disabled'
Write-Host "Selective Suspend -> Disabled" -ForegroundColor Green

if (Get-NetAdapter -Name 'Radmin VPN' -ErrorAction SilentlyContinue) {
  Set-NetIPInterface -InterfaceAlias 'Radmin VPN' -InterfaceMetric 5000
  Write-Host "Radmin VPN metric -> 5000" -ForegroundColor Green
}
Set-NetIPInterface -InterfaceAlias 'Wi-Fi' -InterfaceMetric 25
Write-Host "Wi-Fi metric -> 25" -ForegroundColor Green

# USB selective suspend OFF (AC+DC)
powercfg /SETACVALUEINDEX SCHEME_CURRENT 2a737441-1930-4402-8d77-b2bebba308a3 48e6b7a6-50f5-4782-a5d4-53bb8f07e226 0
powercfg /SETDCVALUEINDEX SCHEME_CURRENT 2a737441-1930-4402-8d77-b2bebba308a3 48e6b7a6-50f5-4782-a5d4-53bb8f07e226 0
# Wireless adapter power saving = Maximum Performance (AC+DC)
powercfg /SETACVALUEINDEX SCHEME_CURRENT 19cbb8fa-5279-450e-9fac-8a3d5fedd0c1 12bbebe6-58d6-4636-95bb-3217ef867c1a 0
powercfg /SETDCVALUEINDEX SCHEME_CURRENT 19cbb8fa-5279-450e-9fac-8a3d5fedd0c1 12bbebe6-58d6-4636-95bb-3217ef867c1a 0
powercfg /SETACTIVE SCHEME_CURRENT
Write-Host "USB selective suspend OFF; WiFi power = Max Performance" -ForegroundColor Green

Write-Host "=== AFTER ===" -ForegroundColor Cyan
Get-NetAdapterAdvancedProperty -Name 'Wi-Fi' |
  Where-Object { $_.DisplayName -match 'Selective|Suspend|Buffer' } |
  Format-Table DisplayName, DisplayValue -AutoSize
Get-NetIPInterface -InterfaceAlias 'Radmin VPN', 'Wi-Fi' -AddressFamily IPv4 -ErrorAction SilentlyContinue |
  Format-Table InterfaceAlias, InterfaceMetric, NlMtu -AutoSize

Write-Host "DONE. Restart PEAK and test. For gaming, also quit Radmin VPN if you don't need it." -ForegroundColor Yellow
Pause
