# diagnostico-servico.ps1 - por que o servico LupaLeitor parou e nao voltou? So le; nao muda nada.
#
# Rode no PowerShell COMO ADMINISTRADOR, na maquina do leitor:
#   powershell -ExecutionPolicy Bypass -File .\packaging\windows\diagnostico-servico.ps1
# e cole a saida para quem for analisar. Nao mostra segredos (o leitor.toml nao e lido).

param([string]$Raiz = 'C:\lupa-leitor', [int]$Dias = 7)
$SERVICO = 'LupaLeitor'
function Titulo([string]$t) { Write-Host "`n== $t ==" -ForegroundColor Cyan }

Titulo 'Maquina'
$so = Get-CimInstance Win32_OperatingSystem
Write-Host "  $($so.Caption)  |  ligada desde $($so.LastBootUpTime)  |  agora $(Get-Date)"

Titulo 'Servico'
$s = Get-Service $SERVICO -ErrorAction SilentlyContinue
if (-not $s) { Write-Host '  servico LupaLeitor NAO existe' } else {
    $w = Get-CimInstance Win32_Service -Filter "Name='$SERVICO'"
    Write-Host "  estado $($s.Status)  |  partida $($s.StartType) (atrasada: $($w.DelayedAutoStart))  |  conta $($w.StartName)  |  ultimo codigo $($w.ExitCode)"
    sc.exe qfailure $SERVICO | Select-Object -Skip 1 | ForEach-Object { "  $_" }
    sc.exe qfailureflag $SERVICO | Select-Object -Skip 1 | ForEach-Object { "  $_" }
}
$t = Get-ScheduledTask -TaskName 'Lupa Leitor - vigia' -ErrorAction SilentlyContinue
Write-Host "  tarefa vigia: $(if ($t) { $t.State } else { 'nao existe (instalador antes da 0.1.16)' })"

Titulo "Eventos do Windows sobre o servico ($Dias dias)"
# 7031/7034 = caiu; 7036 = entrou/parou; 7000/7009/7011/7023/7024 = nao conseguiu subir; 6005/6006/6008/1074 = boot/desligar
$desde = (Get-Date).AddDays(-$Dias)
Get-WinEvent -FilterHashtable @{LogName = 'System'; StartTime = $desde; Id = 7000, 7009, 7011, 7023, 7024, 7031, 7034, 7036, 6005, 6006, 6008, 1074} -ErrorAction SilentlyContinue |
    Where-Object { $_.Id -in 6005, 6006, 6008, 1074 -or $_.Message -match 'Lupa Leitor|LupaLeitor' } |
    Sort-Object TimeCreated | Select-Object -Last 60 |
    ForEach-Object { "  {0:dd/MM HH:mm:ss}  {1,5}  {2}" -f $_.TimeCreated, $_.Id, (($_.Message -split "`n")[0]).Trim() }

Titulo 'WinSW (ultimas 40 linhas)'
$wrap = Get-ChildItem (Join-Path $Raiz 'logs') -Filter '*wrapper*.log' -ErrorAction SilentlyContinue | Sort-Object LastWriteTime | Select-Object -Last 1
if ($wrap) { Get-Content $wrap.FullName -Tail 40 | ForEach-Object { "  $_" } } else { Write-Host '  sem log do WinSW' }

Titulo 'Leitor: partidas, paradas e erros (ultimas 40)'
$err = Join-Path $Raiz 'logs\LupaLeitor.err.log'
if (Test-Path $err) {
    Get-Content $err -Encoding UTF8 -Tail 20000 |
        Select-String -Pattern 'Lupa Leitor 0\.|pedido de parada|parado\.|sem pedido de parada|ERROR|CRITICAL|Traceback' |
        Select-Object -Last 40 | ForEach-Object { "  $($_.Line)" }
} else { Write-Host "  sem $err" }

Titulo 'Tailscale'
$ts = (Get-Command tailscale -ErrorAction SilentlyContinue).Source
if (-not $ts) { $ts = Join-Path $env:ProgramFiles 'Tailscale\tailscale.exe' }
if (Test-Path $ts) {
    Write-Host "  servico Tailscale: $((Get-Service Tailscale -ErrorAction SilentlyContinue).Status)"
    $prefs = & $ts debug prefs 2>$null | Out-String
    $ud = [regex]::Match($prefs, '"ForceDaemon":\s*(true|false)').Groups[1].Value
    Write-Host "  unattended (conecta sem ninguem logado): $(if ($ud) { $ud } else { 'nao sei' })"
    & $ts status --self=true --peers=false 2>&1 | Select-Object -First 3 | ForEach-Object { "  $_" }
} else { Write-Host '  Tailscale nao encontrada' }
