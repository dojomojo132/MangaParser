@echo off
rem Interfeis raskladki mangi na A4 (Canon MP220): http://127.0.0.1:43125/
cd /d "%~dp0"
rem Panel uzhe zapushchena? Ne zapuskat vtoroi server (i ne rvat skachivanie) - prosto otkryt brauzer.
powershell -NoProfile -Command "try{$b=Invoke-RestMethod http://127.0.0.1:43125/api/busy -TimeoutSec 3; if($b.busy){Write-Host 'Panel uzhe rabotaet, idet zadacha:' ($b.jobs|%%{$_.kind}) }else{Write-Host 'Panel uzhe rabotaet'}; exit 0}catch{exit 1}"
if %errorlevel%==0 (
  explorer http://127.0.0.1:43125/
  rem perezapusk - tolko cherez restart-ui.ps1 (zhdet okonchaniya skachivaniya/sborki)
  pause
  exit /b 0
)
start "" /min cmd /c "ping -n 3 127.0.0.1 >nul & explorer http://127.0.0.1:43125/"
python -m print_layout.server %*
pause
