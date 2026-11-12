# Открыть панель «Манга → печать»: если сервер на порту не отвечает — запустить его скрыто (без окна консоли),
# дождаться и открыть http://127.0.0.1:<порт>/ в браузере по умолчанию. Второй сервер не запускается.
#   open-print-ui.ps1 [-Port 43125] [-NoBrowser] [-DryRun] [-ServerArgs '--print-dry-run ...'] [-WaitSeconds 40]
# Ярлык «Манга — печать.lnk» вызывает его через open-print-ui.vbs (wscript, без окна). Лог: print_out\runlogs\launcher.log
param([int]$Port = 43125, [switch]$NoBrowser, [switch]$DryRun, [string]$ServerArgs = '', [int]$WaitSeconds = 40)
$ErrorActionPreference = 'Stop'
$root = Split-Path -Parent $MyInvocation.MyCommand.Path
$url = "http://127.0.0.1:$Port"
$logDir = Join-Path $root 'print_out\runlogs'
New-Item -ItemType Directory -Force $logDir | Out-Null
$llog = Join-Path $logDir 'launcher.log'
function Log([string]$m) {
    $line = "$(Get-Date -Format 'yyyy-MM-dd HH:mm:ss') [$Port] $m"
    Add-Content -Path $llog -Value $line -Encoding UTF8
    Write-Host $line
}
function Test-Alive { try { $null = Invoke-RestMethod "$url/api/busy" -TimeoutSec 3; return $true } catch { return $false } }
function Test-Listening { return [bool](Get-NetTCPConnection -LocalPort $Port -State Listen -ErrorAction SilentlyContinue) }
function Wait-Alive([int]$sec) {
    $deadline = (Get-Date).AddSeconds($sec)
    while ((Get-Date) -lt $deadline) { if (Test-Alive) { return $true }; Start-Sleep -Milliseconds 500 }
    return (Test-Alive)
}
function Fail([string]$m) {
    Log $m
    if (-not $DryRun) { try { (New-Object -ComObject WScript.Shell).Popup("$m`n`nЛог: $llog", 0, 'Манга — печать', 48) | Out-Null } catch { } }
    exit 1
}
# двойной клик по ярлыку: второй экземпляр ждёт первого и тоже не запускает второй сервер
$mutex = New-Object System.Threading.Mutex($false, "Local\MangaPrintUI-$Port")
$own = $false
try { $own = $mutex.WaitOne(90000) } catch [System.Threading.AbandonedMutexException] { $own = $true }
try {
    if (Test-Alive) {
        Log 'сервер уже работает - новый не запускаю'
    } elseif (Test-Listening) {
        Log 'порт занят, сервер пока не отвечает (стартует?) - жду, второй не запускаю'
        if (-not (Wait-Alive $WaitSeconds)) { Fail "Порт $Port занят, но панель не отвечает $WaitSeconds с." }
    } else {
        $py = Join-Path $env:LOCALAPPDATA 'Programs\Python\Python314\python.exe'
        if (-not (Test-Path $py)) { $py = (Get-Command python -ErrorAction SilentlyContinue).Source }
        if (-not $py) { Fail 'Не найден Python (Python314 или python в PATH).' }
        $argv = @('-m', 'print_layout.server', '--port', "$Port") + @($ServerArgs -split '\s+' | Where-Object { $_ })
        if ($DryRun) {
            Log "сухой прогон: сервер не отвечает - запустил бы скрыто: $py $($argv -join ' ') (папка $root)"
        } else {
            $stamp = Get-Date -Format 'yyyyMMdd-HHmmss'
            $p = Start-Process -FilePath $py -ArgumentList $argv -WorkingDirectory $root -WindowStyle Hidden -PassThru `
                -RedirectStandardOutput "$logDir\server_$stamp.log" -RedirectStandardError "$logDir\server_$stamp.err.log"
            Log "сервер запущен скрыто, pid $($p.Id) - жду ответа"
            if (-not (Wait-Alive $WaitSeconds)) { Fail "Панель не ответила за $WaitSeconds с (pid $($p.Id)), см. server_$stamp.err.log" }
            Log 'сервер отвечает'
        }
    }
    if (-not $NoBrowser) {
        if ($DryRun) { Log "сухой прогон: открыл бы $url/" } else { Start-Process "$url/"; Log "открыт браузер: $url/" }
    }
} finally {
    if ($own) { $mutex.ReleaseMutex() }
    $mutex.Dispose()
}
