"""Configuração do agente: agent.toml (identidade/caminhos/segredos da máquina) e
channels.yaml (as fontes que essa máquina grava).

Validação de estrutura (tipos, obrigatoriedade, regras entre campos) acontece aqui, na carga.
Validação de ambiente (disco existe, tem espaço) é um passo explícito separado
(Config.validate_environment) — não roda sozinha ao importar/instanciar, pra não exigir
filesystem real em todo teste unitário.
"""

from __future__ import annotations

import re
import shutil
import typing
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path
from typing import Literal

import yaml
from pydantic import BaseModel, Field, ValidationError, field_validator, model_validator
from pydantic_settings import (
    BaseSettings,
    PydanticBaseSettingsSource,
    SettingsConfigDict,
    TomlConfigSettingsSource,
)

SEGUNDOS_POR_HORA = 3600
NOME_ARQUIVO_AGENT = "agent.toml"
NOME_ARQUIVO_CHANNELS = "channels.yaml"


class ConfigError(Exception):
    """Erro de configuração com mensagem já pronta pra mostrar ao operador."""


# ── agent.toml ────────────────────────────────────────────────────────────────


class AgentInfo(BaseModel):
    name: str = Field(min_length=1, description="Identidade desta máquina, ex.: recorder-maringa-01")


class PathsConfig(BaseModel):
    # HD — vídeo/áudio bruto e miniaturas. Escrita sequencial pesada, sem exigência de latência.
    data_root: Path
    # SSD — catálogo SQLite e scratch. Latência importa, volume escrito é pequeno.
    system_root: Path
    # tmpfs — o HLS curto do "ao vivo" de cada fonte (segmentos de 2 s, janela de ~12 s).
    # Em memória de propósito: são gravações contínuas que nunca precisam sobreviver a um
    # reboot, e no SSD virariam ~24 GB/dia de escrita por canal só de lixo transitório.
    # O systemd cria /run/lupa-recorder (RuntimeDirectory=). None desliga o ao vivo.
    live_root: Path | None = Path("/run/lupa-recorder/live")

    @field_validator("data_root", "system_root")
    @classmethod
    def expandir_til(cls, v: Path) -> Path:
        # TOML/pydantic não expande `~` como o shell faz — achado testando ao vivo
        # (2026-08-28): `system_root = "~/lupa-recorder/system"` virava caminho literal
        # com um `~` de verdade no nome, nunca resolvia pra home de ninguém.
        return v.expanduser()

    def disco_do_acervo_disponivel_gb(self) -> float:
        uso = shutil.disk_usage(self.data_root)
        return uso.free / (1024**3)


class RetentionWatermarks(BaseModel):
    """Watermarks do GC por pressão (§6.4 do plano) — independentes por volume."""

    watermark_high_system: float = Field(0.85, gt=0, lt=1)
    watermark_low_system: float = Field(0.70, gt=0, lt=1)
    watermark_high_data: float = Field(0.85, gt=0, lt=1)
    watermark_low_data: float = Field(0.70, gt=0, lt=1)

    @model_validator(mode="after")
    def low_menor_que_high(self) -> RetentionWatermarks:
        if self.watermark_low_system >= self.watermark_high_system:
            raise ValueError("watermark_low_system precisa ser menor que watermark_high_system")
        if self.watermark_low_data >= self.watermark_high_data:
            raise ValueError("watermark_low_data precisa ser menor que watermark_high_data")
        return self


class SecurityConfig(BaseModel):
    hmac_secret: str = Field(min_length=16, description="Segredo do auth HMAC da HTTP local (sub-etapa 1.7)")


class HttpConfig(BaseModel):
    """Servidor HTTP local do agente (sub-etapa 1.7, plano §11.3). Escuta em 127.0.0.1
    E no IP da tailnet, nunca em 0.0.0.0 (plano §10) — o IP da tailnet é autodetectado
    (`tailscale ip -4`, com fallback), ou fixado aqui quando a detecção não serve."""

    port: int = Field(8383, gt=0, lt=65536)
    bind_tailnet: bool = Field(
        default=True,
        description="Também escutar no IP da tailnet além do loopback. Desligar só faz "
        "sentido em teste local, onde não há tailnet.",
    )
    tailnet_ip: str | None = Field(
        default=None,
        description="Fixa o IP da tailnet em que escutar, pulando a autodetecção. "
        "Normalmente desnecessário — o agente roda `tailscale ip -4`.",
    )


class LupaConfig(BaseModel):
    """Conversa com a Lupa (MVP 20/12): heartbeat e, depois, os trabalhos de corte de clipe.
    Opcional — sem esta seção o gravador grava normalmente, só não aparece na Lupa."""

    url: str = Field(description="Base da Lupa, ex.: https://lupanews.app.br")
    recorder_key: str = Field(
        min_length=16, description="Saída de `manage.py criar_gravador <slug>` na Lupa (lrk_...)."
    )
    intervalo_heartbeat_s: int = Field(default=60, ge=15, le=600)

    @field_validator("url")
    @classmethod
    def sem_barra_final(cls, v: str) -> str:
        if not v.startswith(("https://", "http://")):
            raise ValueError("url da Lupa precisa começar com https:// (ou http:// em teste)")
        return v.rstrip("/")


class AgentConfig(BaseSettings):
    """Carrega de um agent.toml. Também aceita override por variável de ambiente
    (prefixo LUPA_RECORDER_, ex.: LUPA_RECORDER_AGENT__NAME=foo) — útil em teste/systemd,
    sem precisar de um agent.toml de verdade.
    """

    model_config = SettingsConfigDict(
        toml_file=NOME_ARQUIVO_AGENT,
        env_prefix="LUPA_RECORDER_",
        env_nested_delimiter="__",
    )

    agent: AgentInfo
    paths: PathsConfig
    retention: RetentionWatermarks = Field(default_factory=RetentionWatermarks)
    security: SecurityConfig
    http: HttpConfig = Field(default_factory=HttpConfig)
    lupa: LupaConfig | None = None

    @classmethod
    def settings_customise_sources(
        cls,
        settings_cls: type[BaseSettings],
        init_settings: PydanticBaseSettingsSource,
        env_settings: PydanticBaseSettingsSource,
        dotenv_settings: PydanticBaseSettingsSource,
        file_secret_settings: PydanticBaseSettingsSource,
    ) -> tuple[PydanticBaseSettingsSource, ...]:
        # env pode sobrescrever o que o toml disse; toml é a base.
        return (env_settings, TomlConfigSettingsSource(settings_cls))


def load_agent_config(path: Path | str = NOME_ARQUIVO_AGENT) -> AgentConfig:
    path = Path(path)
    if not path.exists():
        raise ConfigError(
            f"{path} não existe. Copie agent.toml.example pra {path} e ajuste os valores "
            "pra esta máquina (nunca commite o arquivo real — tem segredo dentro)."
        )

    class _AgentConfig(AgentConfig):
        model_config = SettingsConfigDict(
            toml_file=path,
            env_prefix="LUPA_RECORDER_",
            env_nested_delimiter="__",
        )

    try:
        return _AgentConfig()
    except Exception as exc:  # ValidationError do pydantic já tem mensagem boa; só rotula a origem
        raise ConfigError(f"{path} inválido: {exc}") from exc


# ── channels.yaml ────────────────────────────────────────────────────────────


class SourceKind(StrEnum):
    tv = "tv"
    radio = "radio"


class Protocol(StrEnum):
    http = "http"
    hls = "hls"
    rtsp = "rtsp"
    youtube = "youtube"
    dvb = "dvb"
    # placa de captura HDMI→USB (UVC) — /dev/videoN + placa de som ALSA da própria placa.
    # Achado de campo 01/12/2026: a placa entrega vídeo cru (MJPEG), então aqui NÃO existe
    # `-c copy` — é a exceção de encode prevista no plano (princípio #6).
    v4l2 = "v4l2"


class UrlResolver(StrEnum):
    static = "static"
    http_refresh = "http_refresh"
    yt_dlp = "yt_dlp"
    # 0.3.34 (E4 do plano de renovação de link): abre a página num Chromium sem tela e pega o link
    # do stream no tráfego de rede (Globo, Band, rádio com token). Ver resolve/navegador.py.
    navegador = "navegador"


class Tier(StrEnum):
    critical = "critical"
    standard = "standard"
    background = "background"


@dataclass(frozen=True)
class PerfilEncode:
    """Perfil de acervo com encode (só para `protocol=v4l2`). Números do teste de campo de
    01/12/2026 na placa MS2109: x264 veryfast 720p30 a 2 Mbit/s ≈ 0,94 núcleo do i9-11900F
    com entrada 1080p MJPEG, ~23 GB/dia."""

    largura: int
    altura: int
    bitrate: str
    maxrate: str
    bufsize: str


# Fontes de rede: `-c copy` é a regra (M4 do plano). Fontes `v4l2`: obrigatoriamente um perfil
# de encode — não existe cópia de vídeo cru. `qsv-*`/`vaapi-*` entram quando houver máquina com
# encoder por hardware (GRV-08/GRV-09); DVB segue adiado (GRV-01).
PERFIS_COPIA = frozenset({"copy"})
PERFIS_ENCODE: dict[str, PerfilEncode] = {
    "x264-720p": PerfilEncode(1280, 720, "2000k", "2500k", "4000k"),
    "x264-480p": PerfilEncode(854, 480, "1200k", "1500k", "2400k"),
}
PERFIS_SUPORTADOS_NESTA_FASE = PERFIS_COPIA | frozenset(PERFIS_ENCODE)

# Retenção alvo por tier, em dias — §6.4 do plano, mesmos números que o GC (sub-etapa 1.5) usa.
RETENCAO_DIAS_POR_TIER = {
    Tier.critical: 7,
    Tier.standard: 5,
    Tier.background: 2,
}


# A mesma regra das rotas do servidor local (http/app.py) e da tela Gravadores da Lupa.
_SLUG_VALIDO = re.compile(r"[a-z0-9-]+")


class SourceConfig(BaseModel):
    id: int = Field(gt=0)
    slug: str = Field(min_length=1, max_length=64)
    kind: SourceKind
    protocol: Protocol
    url: str | None = None
    url_resolver: UrlResolver = UrlResolver.static
    quality_profile: str | None = Field(
        default=None,
        description="Ex.: '480p'. YouTube/Dailymotion (yt_dlp) e, desde a 0.3.45, HLS: a maior variante até essa altura",
    )
    url_refresh_url: str | None = Field(
        default=None,
        description=(
            "Endpoint HTTP que devolve JSON com a URL fresca — só pra url_resolver=http_refresh. "
            "Precisa ser um endpoint de API de verdade (visível no Network do navegador como um "
            "XHR), não a página em si (plano §8.4). Sem isso identificado, a fonte não pode usar "
            "http_refresh — cadastre como static e atualize a URL à mão enquanto isso."
        ),
    )
    url_refresh_json_path: str = Field(
        default="url", description="Chave no JSON de url_refresh_url onde a URL fresca está."
    )
    refresh_interval_seconds: int = Field(
        default=2400,
        gt=0,
        description=(
            "Intervalo do refresh periódico — default 40min, dentro da janela 30-45min decidida "
            "depois do GRV-04 fechar (tolerância real medida: ≥3h)."
        ),
    )
    # ── só url_resolver=navegador (0.3.34) ──
    pagina_url: str | None = Field(
        default=None,
        description=(
            "Página com o player ao vivo. Com url_resolver=navegador, o link sai daqui a cada "
            "renovação; com static, é o plano B da rádio que muda de servidor (E4b)."
        ),
    )
    conta: str | None = Field(
        default=None,
        pattern=r"^[a-z0-9-]{1,64}$",
        description="Slug da conta de login (perfil em /var/lib/lupa-recorder/sessoes/<conta>/).",
    )
    padrao_link: str | None = Field(
        default=None,
        max_length=200,
        description=r"Expressão regular do link procurado no tráfego; padrão: \.m3u8 (hls) ou áudio (http).",
    )
    cliques: list[str] = Field(
        default_factory=list,
        max_length=5,
        description='Botões a clicar antes do player tocar: o texto (ex.: "Aceitar") ou `css:<seletor>` '
        "(ex.: `css:#play`, botão só com ícone). Procura também dentro de quadros (iframe).",
    )

    archive_profile: str = "copy"
    tier: Tier = Tier.standard
    transcribable: bool = False
    segment_seconds: int = Field(default=240, gt=0)
    thumbnails: bool = False
    # Saída "ao vivo" (HLS curto em live_root) gerada pelo MESMO ffmpeg da gravação, via
    # muxer `tee` — a placa de captura só abre para um processo por vez (achado 01/12/2026),
    # então o ao vivo não pode ser um segundo ffmpeg. Falha no ao vivo não derruba a gravação.
    live: bool = True

    # ── só protocol=v4l2 (placa de captura) ──
    video_device: str | None = Field(
        default=None,
        description=(
            "Ex.: /dev/v4l/by-path/pci-0000:00:14.0-usb-0:4:1.0-video-index0 — use by-path "
            "(porta USB física): placas iguais repetem o nome em by-id."
        ),
    )
    audio_device: str | None = Field(
        default=None, description="Placa ALSA da própria captura, ex.: hw:CARD=MS2109,DEV=0"
    )
    input_format: Literal["mjpeg", "yuyv422"] = "mjpeg"
    # pedir 720p direto à placa evita decodificar 1080p MJPEG só para reduzir depois.
    video_size: str = Field(default="1280x720", pattern=r"^\d{3,4}x\d{3,4}$")
    framerate: int = Field(default=30, gt=0, le=60)

    @field_validator("slug")
    @classmethod
    def slug_valido(cls, v: str) -> str:
        # 0.3.26: só ASCII. O `isalnum()` de antes aceitava acento ("rádio-x"): o canal gravava,
        # mas as rotas do servidor local (`[a-z0-9-]+`) recusavam, e o vídeo não tocava no Estúdio.
        if not _SLUG_VALIDO.fullmatch(v):
            raise ValueError(
                f"slug {v!r} inválido — só minúsculas, números e hífen "
                "(é o que vira nome de pasta no disco: {data_root}/{slug}/...)"
            )
        return v

    @model_validator(mode="after")
    def regras_entre_campos(self) -> SourceConfig:
        if SEGUNDOS_POR_HORA % self.segment_seconds != 0:
            raise ValueError(
                f"segment_seconds={self.segment_seconds} não divide {SEGUNDOS_POR_HORA} "
                "(3600) — o corte deriva ao longo do dia em vez de cair certo na virada de hora. "
                "Plano §7.5."
            )
        if self.thumbnails and self.kind != SourceKind.tv:
            raise ValueError(
                f"fonte {self.slug!r}: thumbnails=true só faz sentido em kind=tv "
                "(rádio não tem frame de vídeo pra tirar miniatura)."
            )
        if self.protocol == Protocol.dvb:
            raise ValueError(
                f"fonte {self.slug!r}: protocol=dvb ainda não é suportado nesta fase "
                "(GRV-01 — placa DVB adiada por custo). Cadastre fontes de rede por enquanto."
            )
        if self.protocol == Protocol.v4l2:
            self._validar_v4l2()
        else:
            if self.protocol != Protocol.dvb and not self.url and self.url_resolver != UrlResolver.navegador:
                raise ValueError(
                    f"fonte {self.slug!r}: url é obrigatória pra protocol={self.protocol}"
                )
            if self.video_device or self.audio_device:
                raise ValueError(
                    f"fonte {self.slug!r}: video_device/audio_device só valem pra protocol=v4l2."
                )
            if self.archive_profile not in PERFIS_COPIA:
                raise ValueError(
                    f"fonte {self.slug!r}: archive_profile={self.archive_profile!r} não vale pra "
                    f"fonte de rede — só {sorted(PERFIS_COPIA)} (-c copy é a regra, plano M4; "
                    "perfis de encode são só pra protocol=v4l2)."
                )
        if self.protocol == Protocol.youtube and self.url_resolver != UrlResolver.yt_dlp:
            raise ValueError(
                f"fonte {self.slug!r}: protocol=youtube precisa de url_resolver=yt_dlp "
                "(achado de campo da Fase 0 — não tem formato combinado, precisa resolver via yt-dlp)."
            )
        if self.url_resolver == UrlResolver.http_refresh and not self.url_refresh_url:
            raise ValueError(
                f"fonte {self.slug!r}: url_resolver=http_refresh precisa de url_refresh_url "
                "(o endpoint de API que devolve a URL fresca em JSON — plano §8.4). Sem esse "
                "endpoint identificado, cadastre como url_resolver=static por enquanto."
            )
        if self.url_refresh_url and self.url_resolver != UrlResolver.http_refresh:
            raise ValueError(
                f"fonte {self.slug!r}: url_refresh_url só faz sentido com url_resolver=http_refresh."
            )
        self._validar_navegador()
        return self

    def _validar_navegador(self) -> None:
        navegador = self.url_resolver == UrlResolver.navegador
        if navegador and not self.pagina_url:
            raise ValueError(
                f"fonte {self.slug!r}: url_resolver=navegador precisa de pagina_url (a página com o player)."
            )
        if navegador and self.protocol not in (Protocol.hls, Protocol.http):
            raise ValueError(f"fonte {self.slug!r}: url_resolver=navegador só vale para protocol=hls ou http.")
        if self.pagina_url:
            if not self.pagina_url.startswith(("http://", "https://")):
                raise ValueError(f"fonte {self.slug!r}: pagina_url precisa começar com http:// ou https://.")
            if not navegador and self.url_resolver != UrlResolver.static:
                raise ValueError(
                    f"fonte {self.slug!r}: pagina_url só vale com url_resolver=navegador, ou static (plano B)."
                )
        if not navegador and self.conta:
            raise ValueError(f"fonte {self.slug!r}: conta só vale com url_resolver=navegador.")
        # 0.3.36: padrao_link e cliques valem também no plano B (link fixo com pagina_url)
        if not navegador and not self.pagina_url and (self.padrao_link or self.cliques):
            raise ValueError(
                f"fonte {self.slug!r}: padrao_link e cliques só valem com url_resolver=navegador "
                "ou com pagina_url (plano B)."
            )
        if self.padrao_link:
            try:
                re.compile(self.padrao_link)
            except re.error as exc:
                raise ValueError(f"fonte {self.slug!r}: padrao_link não é uma expressão válida ({exc}).") from exc
        if any(not c.strip() or len(c) > 80 for c in self.cliques):
            raise ValueError(f"fonte {self.slug!r}: cada texto de clique precisa de 1 a 80 caracteres.")

    def _validar_v4l2(self) -> None:
        if self.kind != SourceKind.tv:
            raise ValueError(f"fonte {self.slug!r}: protocol=v4l2 é placa de vídeo — use kind=tv.")
        if not self.video_device:
            raise ValueError(
                f"fonte {self.slug!r}: protocol=v4l2 precisa de video_device "
                "(de preferência /dev/v4l/by-path/...)."
            )
        if self.url:
            raise ValueError(f"fonte {self.slug!r}: protocol=v4l2 não usa url (usa video_device).")
        if self.url_resolver != UrlResolver.static:
            raise ValueError(f"fonte {self.slug!r}: protocol=v4l2 só aceita url_resolver=static.")
        if self.archive_profile not in PERFIS_ENCODE:
            raise ValueError(
                f"fonte {self.slug!r}: protocol=v4l2 precisa de um perfil de encode em "
                f"archive_profile — {sorted(PERFIS_ENCODE)} (vídeo cru da placa não tem -c copy)."
            )

    @property
    def perfil_encode(self) -> PerfilEncode | None:
        return PERFIS_ENCODE.get(self.archive_profile)


class ChannelsConfig(BaseModel):
    sources: list[SourceConfig] = Field(default_factory=list)

    @model_validator(mode="after")
    def sem_duplicata(self) -> ChannelsConfig:
        ids = [s.id for s in self.sources]
        if len(ids) != len(set(ids)):
            repetidos = sorted({i for i in ids if ids.count(i) > 1})
            raise ValueError(f"ids duplicados em channels.yaml: {repetidos}")
        slugs = [s.slug for s in self.sources]
        if len(slugs) != len(set(slugs)):
            repetidos = sorted({s for s in slugs if slugs.count(s) > 1})
            raise ValueError(f"slugs duplicados em channels.yaml: {repetidos}")
        return self


def _erro_curto(exc: Exception) -> str:
    if isinstance(exc, ValidationError):
        return "; ".join(str(e.get("msg", "")).removeprefix("Value error, ") for e in exc.errors())
    return str(exc)


def validar_canais(lista: list, atuais: list | None = None, *, modelo: type[BaseModel] = ChannelsConfig):
    """Valida canal por canal (0.3.12): um canal errado não derruba os outros.

    - canal inválido que já existia (mesmo slug em `atuais`): continua com a versão de antes,
      que está gravando — a gravação nunca para por causa de uma edição errada;
    - canal inválido novo: fica de fora;
    - id ou slug repetido: fica o primeiro.

    Devolve `(modelo com os canais bons, lista de erros legíveis)`."""
    tipo_do_canal = typing.get_args(modelo.model_fields["sources"].annotation)[0]
    anteriores = {c.slug: c for c in (atuais or [])}
    validos, erros, ids, slugs = [], [], set(), set()
    for bruto in lista or []:
        nome = bruto.get("slug", "?") if isinstance(bruto, dict) else "?"
        try:
            canal = tipo_do_canal.model_validate(bruto)
        except Exception as exc:
            if nome in anteriores:
                canal = anteriores[nome]
                erros.append(f"{nome}: {_erro_curto(exc)} (continua com a configuração anterior)")
            else:
                erros.append(f"{nome}: {_erro_curto(exc)} (canal não aplicado)")
                continue
        if canal.id in ids or canal.slug in slugs:
            erros.append(f"{canal.slug}: id ou identificador repetido (canal não aplicado)")
            continue
        ids.add(canal.id)
        slugs.add(canal.slug)
        validos.append(canal)
    return modelo(sources=validos), erros


def carregar_canais_tolerante(path: Path | str = NOME_ARQUIVO_CHANNELS) -> tuple[ChannelsConfig, list[str]]:
    """Para o `run` (0.3.12): canal errado no arquivo não impede a máquina de ligar e gravar os
    outros. O `doctor` continua estrito (`load_channels_config`): ele deve apontar o erro."""
    path = Path(path)
    if not path.exists():
        raise ConfigError(
            f"{path} não existe. Copie channels.yaml.example pra {path} e cadastre as fontes "
            "desta máquina."
        )
    try:
        bruto = yaml.safe_load(path.read_text()) or {}
    except yaml.YAMLError as exc:
        raise ConfigError(f"{path} inválido: {exc}") from exc
    if not isinstance(bruto, dict):
        raise ConfigError(f"{path} inválido: esperava `sources:` no topo")
    return validar_canais(bruto.get("sources") or [])


def load_channels_config(path: Path | str = NOME_ARQUIVO_CHANNELS) -> ChannelsConfig:
    path = Path(path)
    if not path.exists():
        raise ConfigError(
            f"{path} não existe. Copie channels.yaml.example pra {path} e cadastre as fontes "
            "desta máquina."
        )
    bruto = yaml.safe_load(path.read_text()) or {}
    try:
        return ChannelsConfig.model_validate(bruto)
    except Exception as exc:
        raise ConfigError(f"{path} inválido: {exc}") from exc


# ── config completa ──────────────────────────────────────────────────────────


class Config(BaseModel):
    agent: AgentConfig
    channels: ChannelsConfig
    # Canais com erro no channels.yaml, deixados de fora no `run` (0.3.12). Vão para a Lupa.
    erros_canais: list[str] = Field(default_factory=list, exclude=True)

    model_config = {"arbitrary_types_allowed": True}

    @classmethod
    def load(
        cls,
        agent_path: Path | str = NOME_ARQUIVO_AGENT,
        channels_path: Path | str = NOME_ARQUIVO_CHANNELS,
    ) -> Config:
        return cls(agent=load_agent_config(agent_path), channels=load_channels_config(channels_path))

    def validate_environment(self) -> list[str]:
        """Checagens que precisam do filesystem real — chamado explicitamente (doctor/run),
        nunca no load(). Devolve lista de problemas; vazia == tudo certo.
        """
        problemas: list[str] = []
        for nome, caminho in (
            ("data_root", self.agent.paths.data_root),
            ("system_root", self.agent.paths.system_root),
        ):
            if not caminho.exists():
                problemas.append(f"{nome} ({caminho}) não existe.")
            elif not caminho.is_dir():
                problemas.append(f"{nome} ({caminho}) existe mas não é um diretório.")
            elif shutil.disk_usage(caminho).free < 1024**3:
                problemas.append(f"{nome} ({caminho}) tem menos de 1 GB livre.")
        return problemas
