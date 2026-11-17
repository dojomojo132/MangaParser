<#
  deploy.ps1 — доставка кода из GitHub-репозитория (dojomojo132/MangaParser) на живую панель MangaParser.

  powershell -NoProfile -ExecutionPolicy Bypass -File C:\Users\vgume\GrokTools\MangaParser_repo\tools\deploy.ps1 -DryRun
  powershell -NoProfile -ExecutionPolicy Bypass -File C:\Users\vgume\GrokTools\MangaParser_repo\tools\deploy.ps1 -Ref main
  powershell -NoProfile -ExecutionPolicy Bypass -File C:\Users\vgume\GrokTools\MangaParser_repo\tools\deploy.ps1 -Ref cloud/my-branch
  powershell -NoProfile -ExecutionPolicy Bypass -File C:\Users\vgume\GrokTools\MangaParser_repo\tools\deploy.ps1 -Pr 12
  powershell -NoProfile -ExecutionPolicy Bypass -File C:\Users\vgume\GrokTools\MangaParser_repo\tools\deploy.ps1 -Ref main -InitBase

  Шаги: fetch -> diff (последний задеплоенный коммит из $StateDir\.deployed_commit, по умолчанию D:\Git\MangaParser\.deployed_commit .. цель) -> исключения
  (README.md, .gitignore, requirements.txt, tools/, всё из .gitignore, учётные файлы) -> проверка, что живые файлы
  не правили вручную -> smoke_api.py на копии кода цели (git worktree во %TEMP%, свой свободный порт);
  гейт — нет НОВЫХ FAIL относительно базы (база гоняется тем же smoke, результат кешируется) ->
  ожидание свободной панели (/api/busy, печать, ожидание оборота) -> бэкап .bak-yyyyMMdd-HHmm -> копирование ->
  restart-ui.ps1 -> читающие проверки живой панели -> при неудаче откат и повторный перезапуск.
  Удалённые в репозитории файлы в живой папке НЕ удаляются, только перечисляются.
  Принтеры, спулер и печать не трогаются. -DryRun: только список + smoke на копии, без подмены.
  Коды выхода: 0 — успех; 1 — ошибка/стоп без подмены; 2 — подмена откатена.
  Живая панель с 16.11.2026: D:\Git\MangaParser\versions\mangaparser (-Live); там же restart-ui.ps1 и print_out
  (ссылка на D:\Git\MangaParser\print_out). Старая D:\Git\MangaParser\print_layout — архив в backups, её не трогаем.
#>
param(
  [string]$Ref = 'main',
  [int]$Pr = 0,
  [switch]$DryRun,
  [switch]$InitBase,
  [int]$BusyTimeoutMin = 20,
  [string]$Live = 'D:\Git\MangaParser\versions\mangaparser',
  [string]$StateDir = 'D:\Git\MangaParser',
  [int]$Port = 43125
)
$ErrorActionPreference = 'Continue'
[Console]::OutputEncoding = New-Object System.Text.UTF8Encoding $false
$OutputEncoding = New-Object System.Text.UTF8Encoding $false
$env:PYTHONIOENCODING = 'utf-8'
$Repo = Split-Path -Parent (Split-Path -Parent $MyInvocation.MyCommand.Path)
$Url = "http://127.0.0.1:$Port"
$stamp = Get-Date -Format 'yyyyMMdd-HHmmss'
$bakSfx = '.bak-' + (Get-Date -Format 'yyyyMMdd-HHmm')
$logDir = Join-Path $Live 'print_out\runlogs'
New-Item -ItemType Directory -Force $logDir | Out-Null
$LogFile = Join-Path $logDir "deploy_$stamp.log"
$StateFile = Join-Path $StateDir '.deployed_commit'
$Coucou = 'C:\Users\vgume\Documents\GrokDock-coucou\send-event.ps1'
$Session = "deploy-$stamp"
$py = (Get-Command python -ErrorAction SilentlyContinue).Source
if (-not $py) { $py = Join-Path $env:LOCALAPPDATA 'Programs\Python\Python314\python.exe' }
$script:Wt = $null
$script:label = $Ref

function Log([string]$m, [switch]$Out) {
  Add-Content -LiteralPath $LogFile -Value ((Get-Date -Format 'HH:mm:ss') + ' ' + $m) -Encoding UTF8
  if ($Out) { Write-Host $m }
}
function B64([string]$s) { [Convert]::ToBase64String([Text.Encoding]::UTF8.GetBytes($s)) }
function Coucou([string]$ev, [string]$task) {
  if (-not (Test-Path -LiteralPath $Coucou)) { return }
  try {
    $a = @('-NoProfile', '-ExecutionPolicy', 'Bypass', '-File', $Coucou, '-Event', $ev, '-Agent', 'mangaparser',
      '-Session', $Session, '-BotNameB64', (B64 'MangaParser'))
    if ($task) { $a += @('-TaskB64', (B64 $task)) }
    $r = (& powershell.exe @a 2>&1 | ForEach-Object { "$_" }) -join ' '
    Log "coucou $ev rc=$LASTEXITCODE $r"
  } catch { Log "coucou $ev ошибка: $_" }
}
# git в клоне; stderr в общий вывод, код возврата в $script:grc
function G {
  $o = & git -C $Repo -c core.quotepath=false @args 2>&1 | ForEach-Object { "$_" }
  $script:grc = $LASTEXITCODE
  return $o
}
function Blob([string]$commit, [string]$path) {
  $o = & git -C $Repo rev-parse --verify --quiet "${commit}:$path" 2>$null
  if ($LASTEXITCODE -ne 0) { return $null }
  return ("$o").Trim()
}
function LiveHash([string]$path) {
  $lp = Join-Path $Live ($path -replace '/', '\')
  if (-not (Test-Path -LiteralPath $lp -PathType Leaf)) { return $null }
  $o = & git -C $Repo hash-object "--path=$path" -- $lp 2>$null
  return (@($o) | Where-Object { "$_" -match '^[0-9a-f]{40}$' } | Select-Object -Last 1)
}
function Remove-Wt {
  if ($script:Wt -and (Test-Path -LiteralPath $script:Wt)) {
    G worktree remove --force $script:Wt | Out-Null
    if (Test-Path -LiteralPath $script:Wt) { Remove-Item -LiteralPath $script:Wt -Recurse -Force -ErrorAction SilentlyContinue }
    G worktree prune | Out-Null
  }
}
function Finish([int]$code, [string]$summary) {
  Log "ИТОГ: $summary" -Out
  Write-Host "Лог: $LogFile"
  Remove-Wt
  $ev = 'Stop'; if ($code -ne 0) { $ev = 'StopFailure' }
  Coucou $ev ("Деплой " + $script:label + ": " + $summary)
  exit $code
}
function Test-Deployable([string]$p) {
  if (@('README.md', '.gitignore', 'requirements.txt') -contains $p) { return 'служебный файл репозитория' }
  if ($p -like 'tools/*') { return 'tools/' }
  $leaf = ($p -split '/')[-1]
  if ($p -like 'print_layout/auth/*' -or @('mangabuff.ru.json', 'hentailib.me.json', '.mobile_pin', 'config.json', 'session.txt') -contains $leaf -or $leaf -like '*.env') {
    return 'учётный файл'
  }
  return $null
}
function Get-PanelState {
  $listen = Get-NetTCPConnection -LocalPort $Port -State Listen -ErrorAction SilentlyContinue
  if (-not $listen) { return @{ up = $false; free = $true; why = 'панель не запущена' } }
  try { $b = Invoke-RestMethod "$Url/api/busy" -TimeoutSec 10 } catch { return @{ up = $true; free = $false; why = '/api/busy не отвечает' } }
  $why = @()
  if ($b.busy) { $why += 'идёт: ' + ((@($b.jobs) | ForEach-Object { "$($_.kind) $($_.stage) $($_.done)/$($_.total)" }) -join '; ') }
  if ([int]$b.print_jobs -gt 0) { $why += "печать: $($b.print_jobs)" }
  try {
    $p = Invoke-RestMethod "$Url/api/print/pending" -TimeoutSec 10
    $cur = @(@($p.pending) | Where-Object { $_ -and $_.current })
    if ($cur.Count -gt 0) { $why += "ждёт оборота/тетради: $($cur.Count)" }
  } catch { $why += '/api/print/pending не отвечает' }
  return @{ up = $true; free = ($why.Count -eq 0); why = ($why -join ', ') }
}
function Wait-Free {
  $deadline = (Get-Date).AddMinutes($BusyTimeoutMin)
  $last = ''
  while ($true) {
    $s = Get-PanelState
    if ($s.free) { Log "панель свободна ($($s.why))"; return $true }
    if ($s.why -ne $last) { Log "ждём: $($s.why)" -Out; $last = $s.why }
    if ((Get-Date) -gt $deadline) { return $false }
    Start-Sleep 15
  }
}
function Get-PanelPid {
  $c = Get-NetTCPConnection -LocalPort $Port -State Listen -ErrorAction SilentlyContinue | Select-Object -First 1
  if ($c) { return $c.OwningProcess }; return $null
}
function Restart-Panel {
  $rs = Join-Path $Live 'restart-ui.ps1'
  # restart-ui запускается через WMI (Win32_Process.Create): новый процесс не наследует наши дескрипторы,
  # иначе python панели держал бы stdout деплоя и вызывающий (пайп, Out-Host) висел бы до её выхода.
  $ro = Join-Path $env:TEMP "mp_deploy_restart_$stamp.out"; $rcf = "$ro.rc"
  Remove-Item -LiteralPath $rcf -ErrorAction SilentlyContinue
  $cmd = "cmd.exe /c powershell.exe -NoProfile -ExecutionPolicy Bypass -File `"$rs`" -WaitMinutes 5 > `"$ro`" 2>&1 & call echo %^errorlevel% > `"$rcf`""
  $cr = Invoke-CimMethod -ClassName Win32_Process -MethodName Create -Arguments @{ CommandLine = $cmd; CurrentDirectory = $Live }
  if ($cr.ReturnValue -ne 0) { Log "restart-ui: не запустился (Win32_Process.Create=$($cr.ReturnValue))" -Out; return 98 }
  $deadline = (Get-Date).AddMinutes(10)
  while (Get-Process -Id $cr.ProcessId -ErrorAction SilentlyContinue) {
    if ((Get-Date) -gt $deadline) { Log 'restart-ui висит дольше 10 мин' -Out; return 99 }
    Start-Sleep 1
  }
  $rc = 97
  try { $rc = [int](("" + (Get-Content -LiteralPath $rcf -TotalCount 1 -ErrorAction Stop)).Trim()) } catch { }
  $txt = ''; try { $txt = (Get-Content -LiteralPath $ro -ErrorAction Stop) -join ' | ' } catch { }
  Log "restart-ui rc=$rc $txt"
  return $rc
}
# только чтение: ничего не печатает и не собирает
function Test-Live {
  $deadline = (Get-Date).AddSeconds(90); $b = $null
  while ((Get-Date) -lt $deadline) {
    try { $b = Invoke-RestMethod "$Url/api/busy" -TimeoutSec 5; if ($null -ne $b.busy) { break } } catch { }
    Start-Sleep 2
  }
  if ($null -eq $b -or $null -eq $b.busy) { return '/api/busy не ответил за 90 с' }
  $bad = @()
  foreach ($u in @('/', '/queue', '/api/busy', '/api/chapters', '/api/pipeline', '/api/print/status', '/api/print/pending', '/api/queue/counts', '/api/layout-settings')) {
    try {
      $r = Invoke-WebRequest "$Url$u" -UseBasicParsing -TimeoutSec 60
      if ($r.StatusCode -ne 200) { $bad += "$u -> $($r.StatusCode)"; continue }
      if ($u -like '/api/*') { $null = $r.Content | ConvertFrom-Json }
      elseif ($r.Content -notmatch '<html|<!doctype') { $bad += "$u -> не html" }
      Log "  live OK $u ($($r.Content.Length) байт)"
    } catch { $bad += "$u -> $($_.Exception.Message)" }
  }
  if ($bad.Count) { return ($bad -join '; ') }
  return $null
}

# ---------------------------------------------------------------- 1. fetch и цель
if ($Pr -gt 0) { $script:label = "PR #$Pr" }
Log "deploy.ps1 repo=$Repo live=$Live state=$StateFile ref=$Ref pr=$Pr dry=$DryRun init=$InitBase"
$mode = ''; if ($DryRun) { $mode = ' (проверка)' }
Coucou 'UserPromptSubmit' ("Деплой MangaParser: " + $script:label + $mode)
if (-not (Test-Path -LiteralPath (Join-Path $Live 'print_layout\server.py'))) { Finish 1 "нет живого проекта $Live" }
if (-not (Test-Path -LiteralPath (Join-Path $Live 'restart-ui.ps1'))) { Finish 1 "нет $Live\restart-ui.ps1" }

$o = G fetch origin --prune; Log ("fetch: " + ($o -join ' | '))
if ($script:grc -ne 0) { Finish 1 'git fetch не удался (сеть или вход gh)' }
if ($Pr -gt 0) {
  $o = G fetch origin "+refs/pull/$Pr/head:refs/remotes/origin/pr/$Pr"; Log ("fetch pr: " + ($o -join ' | '))
  if ($script:grc -ne 0) { Finish 1 "PR #$Pr не найден" }
  $target = "origin/pr/$Pr"
} else {
  G rev-parse --verify --quiet "refs/remotes/origin/$Ref" | Out-Null
  if ($script:grc -eq 0) { $target = "origin/$Ref" } else { $target = $Ref }
}
$sha = (G rev-parse --verify "$target^{commit}" | Select-Object -Last 1)
if ($script:grc -ne 0) { Finish 1 "ветка или коммит '$target' не найдены" }
$sha = "$sha".Trim(); $short = $sha.Substring(0, 7)
$subj = (G log -1 --format=%s $sha) -join ' '
Log "цель: $target = $sha ($subj)" -Out

$base = $null
if (Test-Path -LiteralPath $StateFile) { $base = ("" + (Get-Content -LiteralPath $StateFile -TotalCount 1)).Trim() }
if (-not $InitBase) {
  if (-not $base) { Finish 1 "нет ${StateFile}: сначала запусти с -InitBase" }
  G cat-file -e "$base^{commit}" | Out-Null
  if ($script:grc -ne 0) { Finish 1 "задеплоенный коммит $base не найден в клоне" }
  Log "база (задеплоено): $base" -Out
}

# ---------------------------------------------------------------- 2. копия кода цели (worktree, байты как в репо)
$script:Wt = Join-Path $env:TEMP "mp_deploy_$stamp"
$o = & git -C $Repo -c core.autocrlf=false -c core.quotepath=false worktree add --detach $script:Wt $sha 2>&1 | ForEach-Object { "$_" }
Log ("worktree: " + ($o -join ' | '))
if ($LASTEXITCODE -ne 0 -or -not (Test-Path -LiteralPath $script:Wt)) { Finish 1 'не удалось сделать копию кода цели' }

# ---------------------------------------------------------------- 3. список изменений
$changes = @()
if ($InitBase) {
  $all = G -c core.autocrlf=false ls-tree -r --name-only $sha
  foreach ($p in $all) { if ($p) { $changes += [pscustomobject]@{ st = 'M'; path = "$p" } } }
} else {
  $raw = (& git -C $Repo -c core.quotepath=false diff --no-renames --name-status -z $base $sha) -join ''
  $parts = @($raw -split [char]0 | Where-Object { $_ -ne '' })
  for ($i = 0; $i + 1 -lt $parts.Count; $i += 2) { $changes += [pscustomobject]@{ st = $parts[$i].Substring(0, 1); path = $parts[$i + 1] } }
}
$ignored = @{}
if ($changes.Count) {
  $ig = ($changes | ForEach-Object { $_.path }) | & git -C $script:Wt -c core.quotepath=false check-ignore --no-index --stdin 2>$null
  foreach ($x in @($ig)) { if ($x) { $ignored["$x"] = 1 } }
}
$toCopy = @(); $skipped = @(); $deleted = @(); $conflicts = @(); $same = 0
foreach ($c in $changes) {
  $why = Test-Deployable $c.path
  if (-not $why -and $ignored.ContainsKey($c.path)) { $why = '.gitignore' }
  if ($why) { $skipped += "$($c.path) ($why)"; continue }
  if ($c.st -eq 'D') { $deleted += $c.path; continue }
  $tb = Blob $sha $c.path
  $lh = LiveHash $c.path
  if ($lh -and $lh -eq $tb) { $same++; continue }
  if ($InitBase) { $conflicts += "$($c.path) (отличается от цели)"; continue }
  $bb = $null; if ($c.st -ne 'A') { $bb = Blob $base $c.path }
  if ($lh -and $lh -ne $bb) {
    if ($c.st -eq 'A') { $conflicts += "$($c.path) (уже есть в живой папке и отличается)" } else { $conflicts += $c.path }
    continue
  }
  $toCopy += [pscustomobject]@{ path = $c.path; win = ($c.path -replace '/', '\'); new = (-not $lh) }
}
Log "изменений: $($changes.Count); к замене: $($toCopy.Count); уже совпадают: $same; пропущено: $($skipped.Count); удалено в репо: $($deleted.Count); конфликтов: $($conflicts.Count)" -Out
foreach ($f in $toCopy) { $m = '~'; if ($f.new) { $m = '+' }; Log "  $m $($f.path)" -Out }
foreach ($s in $skipped) { Log "  пропуск: $s" }
foreach ($d in $deleted) { Log "  - $d (удалён в репо, в живой папке оставлен)" -Out }
if ($conflicts.Count) {
  foreach ($x in $conflicts) { Log "  ! $x" -Out }
  if ($InitBase) { Finish 1 "живые файлы не совпадают с $short, базу не записал" }
  Finish 1 "живой файл правили вручную ($($conflicts.Count)): подмена отменена"
}
if ($InitBase) {
  if ($DryRun) { Finish 0 "живые файлы совпадают с $short (dry-run, базу не записал)" }
  Set-Content -LiteralPath $StateFile -Value $sha -Encoding ASCII
  Finish 0 "база записана: $short, живые файлы совпадают"
}
if (-not $toCopy.Count -and -not $DryRun) {
  Set-Content -LiteralPath $StateFile -Value $sha -Encoding ASCII
  # живой код не менялся: результат smoke базы годится и для новой базы
  $sb = Blob $sha 'print_layout/tests/smoke_api.py'
  if ($sb) {
    $bd = Join-Path $Live 'print_out\runlogs\smoke_baseline'; $k = '_' + $sb.Substring(0, 12)
    $from = Join-Path $bd "$base$k.txt"
    if (Test-Path -LiteralPath $from) { Copy-Item -LiteralPath $from -Destination (Join-Path $bd "$sha$k.txt") -Force }
  }
  $extra = ''; if ($deleted.Count) { $extra = ", удалено в репо: $($deleted.Count)" }
  Finish 0 "менять нечего, база = $short$extra"
}

# ---------------------------------------------------------------- 4. smoke на копии
# Полный smoke_api.py на живом коде уже имеет известные FAIL (затенения импортов и т.п.), поэтому гейт —
# «нет НОВЫХ FAIL относительно базы»: базовый коммит прогоняется тем же способом (результат кешируется по sha).
$BaseDir = Join-Path $Live 'print_out\runlogs\smoke_baseline'
New-Item -ItemType Directory -Force $BaseDir | Out-Null
function New-CodeCopy([string]$commit, [string]$dir) {
  $o = & git -C $Repo -c core.autocrlf=false -c core.quotepath=false worktree add --detach $dir $commit 2>&1 | ForEach-Object { "$_" }
  Log ("worktree $($commit.Substring(0,7)): " + ($o -join ' | '))
  if ($LASTEXITCODE -ne 0 -or -not (Test-Path -LiteralPath $dir)) { return $false }
  # локальные настройки (принтер и т.п.) только читаются в копию; в живой папке ничего не меняется
  foreach ($cf in @('print_layout\config.json', 'print_layout\site_requests.json')) {
    $s = Join-Path $Live $cf
    if (Test-Path -LiteralPath $s) { Copy-Item -LiteralPath $s -Destination (Join-Path $dir $cf) -Force }
  }
  return $true
}
# ключ FAIL без случайных частей: имя временной папки smoke и числа
function Norm([string]$k) { return (($k -replace 'mp_smoke_[A-Za-z0-9_#]+', 'mp_smoke_X') -replace '\d+', '#') }
function Invoke-Smoke([string]$dir, [string]$tag) {
  $sm = Join-Path $dir 'print_layout\tests\smoke_api.py'
  if (-not (Test-Path -LiteralPath $sm)) { return $null }
  $env:MP_DATA_ROOT = $Live
  $t0 = Get-Date
  $o = & $py $sm --clean 2>&1 | ForEach-Object { "$_" }
  $rc = $LASTEXITCODE
  foreach ($l in $o) { Log "  $tag| $l" }
  $set = @{}
  foreach ($l in $o) {
    if ($l -match '^\s+FAIL (.*)$') { $set[(Norm ('FAIL ' + $Matches[1]))] = $l.Trim() }
    elseif ($l -match '^\s{5}(\S+?):\d+ (.*затеняет.*)$') { $set[(Norm ('SHADOW ' + $Matches[1] + ' ' + $Matches[2]))] = $l.Trim() }
  }
  return @{ rc = $rc; complete = [bool](@($o | Where-Object { $_ -match '^ИТОГ:' }).Count); set = $set;
    ok = @($o | Where-Object { $_ -match '^\s+OK ' }).Count; fail = @($o | Where-Object { $_ -match '^\s+FAIL ' }).Count;
    sec = [int]((Get-Date) - $t0).TotalSeconds }
}
function Save-Baseline([string]$commit, $res) {
  $f = Join-Path $BaseDir "$commit.txt"
  $lines = @("complete=$($res.complete)") + @($res.set.Keys | Sort-Object)
  Set-Content -LiteralPath $f -Value $lines -Encoding UTF8
}
function Get-Baseline([string]$commit) {
  $f = Join-Path $BaseDir "$commit.txt"
  if (-not (Test-Path -LiteralPath $f)) { return $null }
  $c = @(Get-Content -LiteralPath $f -Encoding UTF8)
  $set = @{}; foreach ($k in ($c | Select-Object -Skip 1)) { if ($k) { $set[(Norm $k)] = 1 } }
  return @{ complete = ($c[0] -eq 'complete=True'); set = $set }
}
$smoke = Join-Path $script:Wt 'print_layout\tests\smoke_api.py'
foreach ($cf in @('print_layout\config.json', 'print_layout\site_requests.json')) {
  $s = Join-Path $Live $cf
  if (Test-Path -LiteralPath $s) { Copy-Item -LiteralPath $s -Destination (Join-Path $script:Wt $cf) -Force }
}
$tres = $null
$smBlob = Blob $sha 'print_layout/tests/smoke_api.py'
$smKey = ''; if ($smBlob) { $smKey = '_' + $smBlob.Substring(0, 12) }
if (Test-Path -LiteralPath $smoke) {
  Log "smoke на копии цели ($short)..." -Out
  $tres = Invoke-Smoke $script:Wt 'T'
  if (-not $tres.complete) { Finish 1 "smoke на копии упал, не дойдя до итога (rc=$($tres.rc)), подмены не было" }
  $bl = Get-Baseline ($base + $smKey)
  if (-not $bl) {
    Log "smoke базы ($($base.Substring(0,7))), один раз, результат кешируется..." -Out
    $bdir = Join-Path $env:TEMP "mp_deploy_base_$stamp"
    if (New-CodeCopy $base $bdir) {
      # тот же smoke_api.py, что у цели, на коде базы: сравниваем код, а не версии тестов
      Copy-Item -LiteralPath $smoke -Destination (Join-Path $bdir 'print_layout\tests\smoke_api.py') -Force
      $bres = Invoke-Smoke $bdir 'B'
      if ($bres) { Log "smoke базы: OK $($bres.ok), FAIL $($bres.fail), $($bres.sec) с" -Out; Save-Baseline ($base + $smKey) $bres; $bl = Get-Baseline ($base + $smKey) }
    }
    G worktree remove --force $bdir | Out-Null
    if (Test-Path -LiteralPath $bdir) { Remove-Item -LiteralPath $bdir -Recurse -Force -ErrorAction SilentlyContinue }
  }
  if (-not $bl -or -not $bl.complete) {
    # новые тесты цели не идут на старом коде базы: сравниваем с базой на её собственном smoke_api.py
    $bl = $null
    foreach ($f in @(Get-ChildItem -LiteralPath $BaseDir -Filter "$base*.txt" -ErrorAction SilentlyContinue | Sort-Object LastWriteTime -Descending)) {
      $c = Get-Baseline $f.BaseName
      if ($c -and $c.complete) { $bl = $c; Log "база: кеш $($f.Name) (smoke базы со своим smoke_api.py)" -Out; break }
    }
    if (-not $bl) {
      Log "smoke базы ($($base.Substring(0,7))) со своим smoke_api.py..." -Out
      $bdir = Join-Path $env:TEMP "mp_deploy_base2_$stamp"
      $obKey = ''; $ob = Blob $base 'print_layout/tests/smoke_api.py'; if ($ob) { $obKey = '_' + $ob.Substring(0, 12) }
      if (New-CodeCopy $base $bdir) {
        $bres = Invoke-Smoke $bdir 'B2'
        if ($bres) { Log "smoke базы: OK $($bres.ok), FAIL $($bres.fail), $($bres.sec) с" -Out; Save-Baseline ($base + $obKey) $bres; $c = Get-Baseline ($base + $obKey); if ($c.complete) { $bl = $c } }
      }
      G worktree remove --force $bdir | Out-Null
      if (Test-Path -LiteralPath $bdir) { Remove-Item -LiteralPath $bdir -Recurse -Force -ErrorAction SilentlyContinue }
    }
    if (-not $bl) { Log 'база для сравнения не получилась: любой FAIL считается новым' -Out }
  }
  $newf = @()
  foreach ($k in $tres.set.Keys) { if (-not $bl -or -not $bl.set.ContainsKey($k)) { $newf += $tres.set[$k] } }
  $known = $tres.set.Count - $newf.Count
  foreach ($l in $newf) { Log "  новый: $l" -Out }
  if ($newf.Count) { Finish 1 "smoke на копии: новых FAIL $($newf.Count) (OK $($tres.ok)), подмены не было" }
  Log "smoke на копии: OK $($tres.ok), новых FAIL 0 (известных $known), $($tres.sec) с" -Out
} else {
  Log 'smoke_api.py в цели нет: только py_compile' -Out
  $o = & $py -m compileall -q (Join-Path $script:Wt 'print_layout') 2>&1 | ForEach-Object { "$_" }
  $src = $LASTEXITCODE; foreach ($l in $o) { Log "  | $l" }
  if ($src -ne 0) { Finish 1 'py_compile не прошёл, подмены не было' }
  Log 'py_compile: OK' -Out
}
if ($DryRun) { Finish 0 "dry-run $short`: к замене $($toCopy.Count), smoke OK, подмены не было" }

# ---------------------------------------------------------------- 5. ждём свободную панель
if (-not (Wait-Free)) { Finish 1 "панель занята дольше $BusyTimeoutMin мин, подмены не было" }

# ---------------------------------------------------------------- 6. бэкап и копирование
$done = New-Object System.Collections.ArrayList
function Rollback {
  foreach ($d in $done) {
    try {
      if ($d.bak) { Copy-Item -LiteralPath $d.bak -Destination $d.dst -Force -ErrorAction Stop; Log "  откат: $($d.dst) <- $($d.bak)" }
      elseif (Test-Path -LiteralPath $d.dst) {
        $rb = "$($d.dst).rolledback"; if (Test-Path -LiteralPath $rb) { $rb = "$($d.dst).rolledback-$stamp" }
        Move-Item -LiteralPath $d.dst -Destination $rb -ErrorAction Stop; Log "  откат: новый $($d.dst) -> $rb"
      }
    } catch { Log "  ОТКАТ НЕ УДАЛСЯ: $($d.dst): $_" -Out }
  }
}
try {
  foreach ($f in $toCopy) {
    $dst = Join-Path $Live $f.win; $srcf = Join-Path $script:Wt $f.win
    $dir = Split-Path -Parent $dst
    if (-not (Test-Path -LiteralPath $dir)) { New-Item -ItemType Directory -Force -Path $dir | Out-Null }
    $bak = $null
    if (Test-Path -LiteralPath $dst) {
      $bak = "$dst$bakSfx"; $k = 2
      while (Test-Path -LiteralPath $bak) { $bak = "$dst$bakSfx-$k"; $k++ }
      Copy-Item -LiteralPath $dst -Destination $bak -Force -ErrorAction Stop
    }
    [void]$done.Add(@{ dst = $dst; bak = $bak })
    Copy-Item -LiteralPath $srcf -Destination $dst -Force -ErrorAction Stop
    Log "  заменён $($f.path)$(if ($bak) { " (бэкап $(Split-Path -Leaf $bak))" } else { ' (новый)' })"
  }
} catch {
  Log "ошибка копирования: $_" -Out
  Rollback
  Finish 2 'копирование не удалось, файлы возвращены (панель не перезапускалась)'
}

# ---------------------------------------------------------------- 7. перезапуск и проверка
$rc = Restart-Panel
$err = $null
if ($rc -ne 0) { $err = "restart-ui.ps1 rc=$rc" } else { $err = Test-Live }
if ($err) {
  Log "живая панель после подмены: $err" -Out
  Rollback
  $rc2 = Restart-Panel
  $err2 = $null; if ($rc2 -ne 0) { $err2 = "restart rc=$rc2" } else { $err2 = Test-Live }
  $pid2 = Get-PanelPid
  if ($err2) { Finish 2 "ОТКАТ сделан, но панель не поднялась: $err2 — нужна ручная проверка" }
  Finish 2 "подмена откатена ($err), панель на старом коде, PID $pid2"
}
Set-Content -LiteralPath $StateFile -Value $sha -Encoding ASCII
if ($tres) { Save-Baseline ($sha + $smKey) $tres }
$pidn = Get-PanelPid
$newn = @($toCopy | Where-Object { $_.new }).Count
$extra = ''; if ($deleted.Count) { $extra = ", удалено в репо: $($deleted.Count) (оставлены)" }
Finish 0 "задеплоено $($script:label) $short`: файлов $($toCopy.Count) (новых $newn)$extra, панель PID $pidn, проверки OK"
