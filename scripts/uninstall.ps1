# Удаляет программу. Аккаунты и сделки остаются в папке данных.
[Console]::OutputEncoding = [Text.Encoding]::UTF8
$Root = Split-Path -Parent $PSScriptRoot
$python = Join-Path $Root 'runtime\python\python.exe'
if (Test-Path -LiteralPath $python) {
    & $python (Join-Path $Root 'run.pyw') --stop
    if ($LASTEXITCODE -ne 0) { Write-Host '  Не удалось закрыть программу, удаление прервано.'; exit 1 }
}
Remove-ItemProperty -Path 'HKCU:\Software\Microsoft\Windows\CurrentVersion\Run' -Name 'AutoSaleCombain' -ErrorAction SilentlyContinue
foreach ($folder in 'Desktop', 'Programs') {
    Remove-Item -LiteralPath (Join-Path ([Environment]::GetFolderPath($folder)) 'Auto Sale Combain.lnk') -ErrorAction SilentlyContinue
}
Remove-Item -LiteralPath (Join-Path $Root 'runtime') -Recurse -Force -ErrorAction SilentlyContinue
Write-Host ''
Write-Host '  Программа удалена. Осталась папка с зашифрованными данными:'
Write-Host "  $env:LOCALAPPDATA\AutoSaleCombain"
Write-Host '  Удалите её вручную, если аккаунты больше не нужны.'
exit 0
