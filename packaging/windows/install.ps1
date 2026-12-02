# install.ps1 - instala ou atualiza o LUPA LEITOR num gravador Windows do sistema legado (SMI).
#
# O Lupa Leitor e um produto PROPRIO (separado do lupa-recorder): ele SO LE as gravacoes do legado
# (D:\Sistema\ftp\arquivos\...) e entrega a Lupa. Nao instala nada no legado, nao altera, nao move
# e nao apaga nenhum arquivo dele.
#
# Como rodar (PowerShell COMO ADMINISTRADOR), de dentro da copia do repositorio lupa-recorder:
#   powershell -ExecutionPolicy Bypass -File .\packaging\windows\install.ps1
# Atualizar = copiar a versao nova do repositorio e rodar o mesmo comando (os dados e a config ficam).
#
# O que ele faz (tudo dentro de C:\lupa-leitor):
#   1. baixa o uv, o ffmpeg e o WinSW em VERSAO FIXA, conferindo o SHA-256;
#   2. instala o Python 3.11.18 (pelo uv) e o lupa-leitor em releases\<versao> e aponta "current";
#   3. cria leitor.toml (com um segredo novo) e canais.yaml, se ainda nao existirem;
#   4. registra o servico do Windows "Lupa Leitor" (id LupaLeitor), que reinicia sozinho se cair;
#   5. libera a porta 8383 no firewall SO para a faixa da Tailscale (100.64.0.0/10).

param([string]$Raiz = 'C:\lupa-leitor')

$ErrorActionPreference = 'Stop'
[Net.ServicePointManager]::SecurityProtocol = [Net.SecurityProtocolType]::Tls12

# --- versoes fixas (regra do projeto: nada de "latest") ---
$UV_URL     = 'https://github.com/astral-sh/uv/releases/download/0.13.10/uv-x86_64-pc-windows-msvc.zip'
$UV_SHA     = '297b3881fe1adfb922becc2c1613202abb41dc83ea5ff43d472aa087ca1f8683'
$FFMPEG_URL = 'https://github.com/GyanD/codexffmpeg/releases/download/7.1.1/ffmpeg-7.1.1-essentials_build.zip'
$FFMPEG_SHA = '04861d3339c5ebe38b56c19a15cf2c0cc97f5de4fa8910e4d47e5e6404e4a2d4'
$WINSW_URL  = 'https://github.com/winsw/winsw/releases/download/v2.12.0/WinSW-x64.exe'
$WINSW_SHA  = '05b82d46ad331cc16bdc00de5c6332c1ef818df8ceefcd49c726553209b3a0da'
$SERVICO    = 'LupaLeitor'

function Passo([string]$texto) { Write-Host "`n== $texto ==" -ForegroundColor Cyan }

function Exigir-Admin {
    $eu = [Security.Principal.WindowsPrincipal][Security.Principal.WindowsIdentity]::GetCurrent()
    if (-not $eu.IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)) {
        throw 'Rode o PowerShell como Administrador.'
    }
}

function Baixar([string]$url, [string]$destino, [string]$sha) {
    if ((Test-Path $destino) -and ((Get-FileHash $destino -Algorithm SHA256).Hash -eq $sha.ToUpper())) { return }
    Write-Host "  baixando $url"
    Invoke-WebRequest -Uri $url -OutFile $destino -UseBasicParsing
    $hash = (Get-FileHash $destino -Algorithm SHA256).Hash
    if ($hash -ne $sha.ToUpper()) {
        Remove-Item $destino -Force
        throw "SHA-256 diferente do esperado em $url (baixado $hash). Nada foi instalado."
    }
}

function Rodar([string]$exe, [string[]]$argumentos) {
    & $exe @argumentos
    if ($LASTEXITCODE -ne 0) { throw "falhou: $exe $($argumentos -join ' ') (codigo $LASTEXITCODE)" }
}

Exigir-Admin
$Repo = (Resolve-Path (Join-Path $PSScriptRoot '..\..')).Path
$versao = ([regex]::Match((Get-Content (Join-Path $Repo 'src\lupa_leitor\__init__.py') -Raw), '__version__ = "([^"]+)"')).Groups[1].Value
if (-not $versao) { throw "nao achei a versao do lupa-leitor em $Repo" }
Write-Host "Lupa Leitor $versao  (repositorio: $Repo)" -ForegroundColor Green

foreach ($p in 'ferramentas', 'ferramentas\downloads', 'releases', 'dados', 'temp', 'logs') {
    New-Item -ItemType Directory -Force -Path (Join-Path $Raiz $p) | Out-Null
}
$dl = Join-Path $Raiz 'ferramentas\downloads'

Passo '1. Ferramentas em versao fixa (uv, ffmpeg, WinSW)'
Baixar $UV_URL (Join-Path $dl 'uv.zip') $UV_SHA
Expand-Archive (Join-Path $dl 'uv.zip') -DestinationPath (Join-Path $Raiz 'ferramentas\uv') -Force
$uv = Join-Path $Raiz 'ferramentas\uv\uv.exe'

Baixar $FFMPEG_URL (Join-Path $dl 'ffmpeg.zip') $FFMPEG_SHA
$ffmpegDir = Join-Path $Raiz 'ferramentas\ffmpeg'
if (-not (Test-Path (Join-Path $ffmpegDir 'bin\ffmpeg.exe'))) {
    $tmp = Join-Path $dl 'ffmpeg-x'
    Expand-Archive (Join-Path $dl 'ffmpeg.zip') -DestinationPath $tmp -Force
    New-Item -ItemType Directory -Force -Path (Join-Path $ffmpegDir 'bin') | Out-Null
    Copy-Item (Join-Path $tmp 'ffmpeg-7.1.1-essentials_build\bin\ffmpeg.exe'), (Join-Path $tmp 'ffmpeg-7.1.1-essentials_build\bin\ffprobe.exe') (Join-Path $ffmpegDir 'bin') -Force
    Remove-Item $tmp -Recurse -Force
}

$winswDir = Join-Path $Raiz 'ferramentas\winsw'
New-Item -ItemType Directory -Force -Path $winswDir | Out-Null
Baixar $WINSW_URL (Join-Path $dl 'WinSW-x64.exe') $WINSW_SHA
$winsw = Join-Path $winswDir "$SERVICO.exe"

Passo "2. Python 3.11.18 e lupa-leitor $versao"
$venv = Join-Path $Raiz "releases\$versao"
$env:UV_PYTHON_INSTALL_DIR = Join-Path $Raiz 'python'
$env:UV_PYTHON_PREFERENCE = 'only-managed'
$env:UV_CACHE_DIR = Join-Path $Raiz 'ferramentas\cache-uv'
$env:UV_PROJECT_ENVIRONMENT = $venv
# Instalacao limpa desta versao (achado de campo 02/12/2026 na BOV06: uma reinstalacao por cima
# saiu com o pacote quebrado). Se o servico roda justamente desta pasta, para antes de apagar.
if (Test-Path $venv) {
    $alvoAtual = (Get-Item (Join-Path $Raiz 'current') -ErrorAction SilentlyContinue).Target
    if ($alvoAtual -and ((@($alvoAtual)[0]).TrimEnd('\') -eq $venv.TrimEnd('\'))) {
        Stop-Service -Name $SERVICO -Force -ErrorAction SilentlyContinue; Start-Sleep -Seconds 3
    }
    Remove-Item $venv -Recurse -Force
}
Push-Location $Repo
try {
    Rodar $uv @('python', 'install')
    # --reinstall-package: o pacote do proprio repo e sempre reconstruido (nada do cache do uv)
    Rodar $uv @('sync', '--frozen', '--no-dev', '--no-editable', '--reinstall-package', 'lupa-recorder')
} finally { Pop-Location }
$instalada = (& (Join-Path $venv 'Scripts\lupa-leitor.exe') --version)
if ($instalada -ne "lupa-leitor $versao") { throw "versao instalada ($instalada) diferente de $versao" }
Write-Host "  $instalada"

Passo '3. Configuracao (leitor.toml e canais.yaml)'
$toml = Join-Path $Raiz 'leitor.toml'
$segredoNovo = $null
if (-not (Test-Path $toml)) {
    $bytes = New-Object byte[] 32
    [Security.Cryptography.RandomNumberGenerator]::Create().GetBytes($bytes)
    $segredoNovo = ([Convert]::ToBase64String($bytes) -replace '[^A-Za-z0-9]', '')
    $conteudo = @"
# Lupa Leitor - configuracao DESTA maquina. Nao compartilhe: tem segredo dentro.
[agent]
name = "leitor-$($env:COMPUTERNAME.ToLower())"

[paths]
system_root = '$Raiz\dados'
data_root = '$Raiz\temp'

[legado]
# vazio = procura ?:\Sistema\ftp\arquivos em todos os discos
raizes = []

[security]
# o MESMO valor vai na Lupa: Gravadores > este gravador > Editar > "Segredo do video"
hmac_secret = "$segredoNovo"

[http]
port = 8383

# Preencha com o que a Lupa mostrou em Gravadores > Novo gravador (a chave aparece uma vez) e
# reinicie o servico: Restart-Service LupaLeitor
# [lupa]
# url = "https://lupanews.app.br"
# recorder_key = "lrk_..."
"@
    [IO.File]::WriteAllText($toml, $conteudo, (New-Object Text.UTF8Encoding $false))
    Write-Host "  criado $toml"
} else {
    Write-Host "  $toml ja existe - mantido"
}
$canais = Join-Path $Raiz 'canais.yaml'
if (-not (Test-Path $canais)) {
    [IO.File]::WriteAllText($canais, "# gerado pela Lupa (Gravadores > Gerenciar pela Lupa)`nsources: []`n", (New-Object Text.UTF8Encoding $false))
}

Passo '4. Servico do Windows "Lupa Leitor"'
$existe = Get-Service -Name $SERVICO -ErrorAction SilentlyContinue
if ($existe -and $existe.Status -ne 'Stopped') { Stop-Service -Name $SERVICO -Force; Start-Sleep -Seconds 3 }
$current = Join-Path $Raiz 'current'
if (Test-Path $current) { cmd /c rmdir "$current" | Out-Null }
New-Item -ItemType Junction -Path $current -Target $venv | Out-Null
Copy-Item (Join-Path $dl 'WinSW-x64.exe') $winsw -Force
$xml = @"
<service>
  <id>$SERVICO</id>
  <name>Lupa Leitor</name>
  <description>Le o acervo do sistema legado SMI e entrega a Lupa (somente leitura).</description>
  <executable>$current\Scripts\lupa-leitor.exe</executable>
  <arguments>run --config "$toml" --canais "$canais"</arguments>
  <workingdirectory>$Raiz</workingdirectory>
  <env name="PATH" value="$ffmpegDir\bin;%PATH%"/>
  <env name="PYTHONIOENCODING" value="utf-8"/>
  <logpath>$Raiz\logs</logpath>
  <log mode="roll-by-size"><sizeThreshold>10240</sizeThreshold><keepFiles>8</keepFiles></log>
  <onfailure action="restart" delay="10 sec"/>
  <resetfailure>1 hour</resetfailure>
  <stoptimeout>30 sec</stoptimeout>
  <startmode>Automatic</startmode>
</service>
"@
[IO.File]::WriteAllText((Join-Path $winswDir "$SERVICO.xml"), $xml, (New-Object Text.UTF8Encoding $false))
if (-not $existe) { Rodar $winsw @('install') }
Start-Service -Name $SERVICO
Write-Host "  servico ${SERVICO}: $((Get-Service -Name $SERVICO).Status)"

Passo '5. Firewall (porta 8383 so para a Tailscale)'
$regra = 'Lupa Leitor (Tailscale)'
if (-not (Get-NetFirewallRule -DisplayName $regra -ErrorAction SilentlyContinue)) {
    New-NetFirewallRule -DisplayName $regra -Direction Inbound -Protocol TCP -LocalPort 8383 -RemoteAddress '100.64.0.0/10' -Action Allow | Out-Null
}
Write-Host "  regra '$regra' ativa"

Passo 'Pronto'
# a Tailscale para Windows instala o comando em Program Files, que nem sempre esta no PATH da sessao
$tailscale = (Get-Command tailscale -ErrorAction SilentlyContinue).Source
if (-not $tailscale) { $tailscale = Join-Path $env:ProgramFiles 'Tailscale\tailscale.exe' }
if (-not (Test-Path $tailscale)) {
    Write-Host '  ATENCAO: Tailscale nao encontrada. Instale a Tailscale para Windows e entre na rede da Lupa' -ForegroundColor Yellow
    Write-Host '  (sem ela o Estudio nao consegue tocar o video desta maquina).' -ForegroundColor Yellow
} else {
    Write-Host "  IP na Tailscale: $(& $tailscale ip -4)"
}
if ($segredoNovo) {
    Write-Host "`n  Segredo do video (cole na Lupa, no cadastro deste gravador):" -ForegroundColor Green
    Write-Host "  $segredoNovo"
}
Write-Host "`n  Proximos passos: preencha a secao [lupa] em $toml e rode: Restart-Service $SERVICO"
Write-Host "  Logs: $Raiz\logs   |   Canais encontrados: & '$current\Scripts\lupa-leitor.exe' descobrir --config '$toml'"
