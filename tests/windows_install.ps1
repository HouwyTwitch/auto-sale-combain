# Полный путь пользователя на Windows. Запускается в CI на временной машине:
# на рабочем компьютере сценарий удалил бы установленную программу.
if (-not $env:CI) { throw 'Только для CI' }
$ErrorActionPreference = 'Stop'

$dir = "$env:RUNNER_TEMP\Мои программы\combain"
New-Item -ItemType Directory -Force $dir | Out-Null
Copy-Item "$env:GITHUB_WORKSPACE\*" $dir -Recurse
# Как на чистой системе: без установленного Python в PATH.
$env:PATH = "$env:SystemRoot\System32;$env:SystemRoot;$env:SystemRoot\System32\WindowsPowerShell\v1.0"
cmd /c "`"$dir\install.bat`" /nolaunch"
$code = $LASTEXITCODE
Get-Content -LiteralPath "$dir\runtime\install.log" -Encoding UTF8 -Tail 30
if ($code) { throw 'install.bat завершился с ошибкой' }

$data = "$env:LOCALAPPDATA\AutoSaleCombain"
$h = @{ 'X-Combain' = '1' }
function Wait-Panel {
  for ($i = 0; $i -lt 60; $i++) {
    try { return Invoke-RestMethod http://127.0.0.1:8787/api/ping -TimeoutSec 2 } catch { Start-Sleep -Milliseconds 500 }
  }
  Get-Content "$data\logs\combain.log" -Encoding UTF8 -ErrorAction SilentlyContinue
  throw 'Панель не запустилась'
}
function Assert($ok, $text) { if (-not $ok) { throw "Не выполнено: $text" }; Write-Host "OK  $text" }

cmd /c "`"$dir\start.bat`" --background"
$ping = Wait-Panel
Assert (-not $ping.initialized) 'первый запуск просит задать пароль'
$listen = Get-NetTCPConnection -State Listen -LocalPort 8787
Assert (($listen.LocalAddress | Select-Object -Unique) -eq '127.0.0.1') 'панель слушает только 127.0.0.1'

$body = @{ password = 'ci-master-pass'; autostart = $true } | ConvertTo-Json
Invoke-RestMethod http://127.0.0.1:8787/api/setup -Method Post -Headers $h -ContentType application/json -Body $body -SessionVariable s | Out-Null
$set = Invoke-RestMethod http://127.0.0.1:8787/api/settings -WebSession $s
Assert ($set.autostart -and $set.auto_unlock) 'автозапуск и DPAPI включены'
$run = (Get-ItemProperty 'HKCU:\Software\Microsoft\Windows\CurrentVersion\Run').AutoSaleCombain
Assert ($run -like '*pythonw.exe*run.pyw*--background') "запись автозапуска: $run"

cmd /c "`"$dir\stop.bat`""
Assert ($LASTEXITCODE -eq 0) 'stop.bat останавливает программу'
Assert (-not (Get-NetTCPConnection -State Listen -LocalPort 8787 -ErrorAction SilentlyContinue)) 'порт освобождён'

# Запуск ровно той командой, которую выполнит Windows при входе.
cmd /c "start `"`" $run"
Wait-Panel | Out-Null
$log = Get-Content "$data\logs\combain.log" -Encoding UTF8 -Raw
Assert (([regex]::Matches($log, 'Приложение запущено')).Count -eq 2) 'боты стартуют без ввода пароля'

# Обновление поверх работающей программы.
cmd /c "`"$dir\install.bat`" /nolaunch"
Assert ($LASTEXITCODE -eq 0) 'обновление закрывает программу и проходит'
$desktop = [Environment]::GetFolderPath('Desktop')
$link = (New-Object -ComObject Shell.Application).NameSpace($desktop).ParseName('Auto Sale Combain.lnk').GetLink
Assert ($link.Path -eq "$dir\runtime\python\pythonw.exe") "ярлык ведёт на программу: $($link.Path)"

cmd /c "`"$dir\uninstall.bat`" /quiet"
Assert (-not (Test-Path -LiteralPath "$dir\runtime")) 'программа удалена'
Assert (Test-Path "$data\combain.db") 'данные пользователя сохранены'
