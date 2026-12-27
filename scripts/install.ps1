# Установка и обновление Auto Sale Combain. Права администратора не нужны.
# Всё ставится в папку runtime рядом с программой и не затрагивает систему.
param([switch]$NoLaunch)

$ErrorActionPreference = 'Stop'
$ProgressPreference = 'SilentlyContinue'
[Console]::OutputEncoding = [Text.Encoding]::UTF8
[Net.ServicePointManager]::SecurityProtocol = [Net.SecurityProtocolType]::Tls12

$PythonUrl  = 'https://www.python.org/ftp/python/3.13.17/python-3.13.17-embed-amd64.zip'
$PythonHash = '9e35319bffedab8b36ad44d8f377cb4f1733bcec257a0b6d04d94f01486ddb38'
$PipUrl     = 'https://files.pythonhosted.org/packages/81/58/267b69da183283de67d6f1567dca30b7725f556a5a96451a096e426097e4/pip-26.3.1-py3-none-any.whl'
$PipHash    = '5a08f47025d7d2502ca1434017098ba9ad26ab253cbfde8065aa4accc0d22afb'

$Root    = Split-Path -Parent $PSScriptRoot
$Runtime = Join-Path $Root 'runtime'
$Target  = Join-Path $Runtime 'python'
$Fresh   = Join-Path $Runtime 'new'
$Temp    = Join-Path $Runtime 'download'

function Step($text) { Write-Host "  $text" }

function Get-Verified($url, $hash, $path) {
    for ($i = 1; ; $i++) {
        try { Invoke-WebRequest -Uri $url -OutFile $path -UseBasicParsing; break }
        catch {
            if ($i -ge 4) { throw "Не удалось скачать $url. Проверьте интернет. ($($_.Exception.Message))" }
            Start-Sleep -Seconds (2 * $i)
        }
    }
    $actual = (Get-FileHash -LiteralPath $path -Algorithm SHA256).Hash
    if ($actual -ne $hash) { throw "Контрольная сумма файла не совпала, установка прервана: $url" }
}

function Remove-Tree($path) {
    if (Test-Path -LiteralPath $path) { Remove-Item -LiteralPath $path -Recurse -Force }
}

function Invoke-Python($exe, [string[]]$arguments, $failure) {
    # Предупреждения в stderr не должны прерывать установку: решает код возврата.
    $ErrorActionPreference = 'Continue'
    # -X utf8: иначе вывод падает, если путь содержит кириллицу.
    & $exe -X utf8 @arguments 2>&1 | ForEach-Object { "$_" } | Add-Content -LiteralPath $Log -Encoding UTF8
    if ($LASTEXITCODE -ne 0) { throw "$failure Подробности: $Log" }
}

function New-Shortcut($folder) {
    if (-not $folder -or -not (Test-Path -LiteralPath $folder)) { return }
    # Shell.Application, а не WScript.Shell: тот не понимает кириллицу на нерусской Windows.
    $name = 'Auto Sale Combain.lnk'
    try {
        New-Item -ItemType File -Force -Path (Join-Path $folder $name) | Out-Null
        $link = (New-Object -ComObject Shell.Application).NameSpace($folder).ParseName($name).GetLink
        $link.Path = Join-Path $Target 'pythonw.exe'
        $link.Arguments = '"' + (Join-Path $Root 'run.pyw') + '"'
        $link.WorkingDirectory = $Root
        $link.SetIconLocation((Join-Path $PSScriptRoot 'combain.ico'), 0)
        $link.Save()
    }
    catch {
        Remove-Item -LiteralPath (Join-Path $folder $name) -ErrorAction SilentlyContinue
        Write-Host "  Ярлык не создан ($($_.Exception.Message)). Запускайте программу через start.bat." -ForegroundColor Yellow
    }
}

try {
    Write-Host ''
    Write-Host '  Auto Sale Combain: установка'
    Write-Host ''
    if (-not [Environment]::Is64BitOperatingSystem -or [Environment]::OSVersion.Version.Major -lt 10) {
        throw 'Нужна 64-разрядная Windows 10 или 11.'
    }
    New-Item -ItemType Directory -Force -Path $Runtime | Out-Null
    $Log = Join-Path $Runtime 'install.log'
    Set-Content -LiteralPath $Log -Value "$(Get-Date -Format s) $Root" -Encoding UTF8

    Remove-Tree $Fresh; Remove-Tree $Temp
    New-Item -ItemType Directory -Force -Path $Temp | Out-Null

    Step '1/4  Скачиваю Python с python.org'
    $zip = Join-Path $Temp 'python.zip'
    Get-Verified $PythonUrl $PythonHash $zip
    Expand-Archive -LiteralPath $zip -DestinationPath $Fresh
    Set-Content -LiteralPath (Join-Path $Fresh 'python313._pth') -Value 'python313.zip', '.', 'Lib\site-packages' -Encoding ASCII

    Step '2/4  Скачиваю компоненты и проверяю контрольные суммы'
    $wheel = Join-Path $Temp 'pip-26.3.1-py3-none-any.whl'
    Get-Verified $PipUrl $PipHash $wheel
    $python = Join-Path $Fresh 'python.exe'
    Invoke-Python $python @(
        (Join-Path $PSScriptRoot 'bootstrap_pip.py'), $wheel, 'install',
        '--require-hashes', '--only-binary', ':all:', '--no-cache-dir', '--progress-bar', 'off', '--disable-pip-version-check',
        '--index-url', 'https://pypi.org/simple',
        '--target', (Join-Path $Fresh 'Lib\site-packages'),
        '-r', (Join-Path $Root 'requirements.lock')
    ) 'Не удалось установить компоненты.'

    Step '3/4  Проверяю сборку'
    Invoke-Python $python @((Join-Path $PSScriptRoot 'check.py')) 'Проверка не пройдена.'

    Step '4/4  Завершаю установку'
    $old = Join-Path $Target 'python.exe'
    if (Test-Path -LiteralPath $old) {
        Invoke-Python $old @((Join-Path $Root 'run.pyw'), '--stop') 'Не удалось закрыть запущенную программу.'
    }
    Remove-Tree $Target
    Move-Item -LiteralPath $Fresh -Destination $Target
    Remove-Tree $Temp
    New-Shortcut ([Environment]::GetFolderPath('Desktop'))
    New-Shortcut ([Environment]::GetFolderPath('Programs'))

    Write-Host ''
    Write-Host '  Готово. Ярлык «Auto Sale Combain» добавлен на рабочий стол.' -ForegroundColor Green
    if (-not $NoLaunch) {
        Write-Host '  Открываю панель в браузере.'
        Start-Process -FilePath (Join-Path $Target 'pythonw.exe') -ArgumentList ('"' + (Join-Path $Root 'run.pyw') + '"') -WorkingDirectory $Root
    }
    exit 0
}
catch {
    Write-Host ''
    Write-Host "  Ошибка: $($_.Exception.Message)" -ForegroundColor Red
    Write-Host '  Запустите install.bat ещё раз. Ваши данные не затронуты.'
    exit 1
}
