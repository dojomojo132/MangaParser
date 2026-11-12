# Безопасный перезапуск панели (http://127.0.0.1:43125/): ждёт, пока не идёт скачивание/«Обновить»/сборка/печать.
#   powershell -ExecutionPolicy Bypass -File restart-ui.ps1 [-WaitMinutes 15] [-Force]
# Очередь (print_out\queue.json): на время ожидания новые задачи не начинаются (hold); идущая загрузка
# дорабатывает. Ждущие и запланированные задачи переживают перезапуск и продолжаются сами.
param([int]$WaitMinutes = 15, [switch]$Force)
$ErrorActionPreference = 'Stop'
$root = Split-Path -Parent $MyInvocation.MyCommand.Path
$url = 'http://127.0.0.1:43125'
$py = (Get-Command python -ErrorAction SilentlyContinue).Source
if (-not $py) { $py = Join-Path $env:LOCALAPPDATA 'Programs\Python\Python314\python.exe' }
function Set-Hold([bool]$on) {
    try { Invoke-RestMethod "$url/api/queue/hold" -Method Post -ContentType 'application/json' `
            -Body (@{ hold = $on; reason = 'restart-ui.ps1' } | ConvertTo-Json) -TimeoutSec 5 | Out-Null } catch { }
}
$conn = Get-NetTCPConnection -LocalPort 43125 -State Listen -ErrorAction SilentlyContinue
if ($conn) {
    Set-Hold $true
    $deadline = (Get-Date).AddMinutes($WaitMinutes)
    while ($true) {
        try { $b = Invoke-RestMethod "$url/api/busy" -TimeoutSec 5 } catch { $b = $null }
        if ($null -eq $b) { Write-Host 'Сервер не отвечает на /api/busy (старая версия?) - проверьте сами'; if (-not $Force) { exit 3 } ; break }
        $q = $b.queue
        $qs = if ($q) { " | очередь: идёт $($q.running), ждёт $($q.waiting), запланировано $($q.scheduled)" } else { '' }
        if (-not $b.busy) { if ($q -and ($q.waiting + $q.scheduled) -gt 0) { Write-Host "Свободно$qs - продолжатся после перезапуска" }; break }
        $what = ($b.jobs | ForEach-Object { "$($_.kind) $($_.stage) $($_.ch_i)/$($_.ch_n)" }) -join '; '
        if ((Get-Date) -gt $deadline) { Set-Hold $false; Write-Host "Занято дольше $WaitMinutes мин: $what$qs - не перезапускаю"; exit 2 }
        Write-Host "Идёт: $what$qs - жду"; Start-Sleep 15
    }
    Stop-Process -Id $conn.OwningProcess -Force; Start-Sleep 1
}
$log = Join-Path $root 'print_out\runlogs'
New-Item -ItemType Directory -Force $log | Out-Null
$stamp = Get-Date -Format 'yyyyMMdd-HHmmss'
$p = Start-Process -FilePath $py -ArgumentList '-m', 'print_layout.server' -WorkingDirectory $root -WindowStyle Hidden `
    -RedirectStandardOutput "$log\server_$stamp.log" -RedirectStandardError "$log\server_$stamp.err.log" -PassThru
Start-Sleep 3
Write-Host "Панель запущена, pid $($p.Id)"
