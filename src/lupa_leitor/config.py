"""Configuração do Lupa Leitor: `leitor.toml` (a máquina) + `canais.yaml` (os canais).

Reaproveita as seções comuns do gravador (`[security]`, `[http]`, `[lupa]`) para o núcleo
(servidor HTTP, cortes, heartbeat) funcionar igual. O que é só do leitor:

- `[legado].raizes` — onde o SMI grava (`D:\\Sistema\\ftp\\arquivos`); vazio = procura em todos
  os discos;
- os canais são **sempre** `protocol = "pasta_legado"`: o leitor recusa qualquer origem de
  gravação (hls, http, youtube, rtsp, v4l2) — isso é coisa do `lupa-recorder`.
"""

from __future__ import annotations

import os
import string
import tomllib
from pathlib import Path
from typing import Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator, model_validator

from lupa_recorder.config import (
    _SLUG_VALIDO,
    ConfigError,
    HttpConfig,
    LupaConfig,
    SecurityConfig,
    SourceKind,
    Tier,
)

PADRAO_RAIZ_LEGADO = r"Sistema\ftp\arquivos"
NOME_ARQUIVO_LEITOR = "leitor.toml"
NOME_ARQUIVO_CANAIS = "canais.yaml"
# Duração nominal dos blocos do legado: TV de 4 em 4 min, rádio de 10 em 10.
NOMINAL_S = {SourceKind.tv: 240, SourceKind.radio: 600}


class Maquina(BaseModel):
    name: str = Field(min_length=1, description="Identidade desta máquina, ex.: leitor-bov06")


class PastasLeitor(BaseModel):
    # catálogo SQLite + cache curto dos pedaços do player
    system_root: Path = Path(r"C:\lupa-leitor\dados")
    # rascunho dos clipes (cortados aqui antes de subir) — o núcleo chama de data_root
    data_root: Path = Path(r"C:\lupa-leitor\temp")
    live_root: None = None  # o leitor não tem ao vivo (o legado só fecha o bloco a cada 4/10 min)


class Legado(BaseModel):
    raizes: list[Path] = Field(default_factory=list, description="Vazio = ?:\\Sistema\\ftp\\arquivos em todos os discos")
    # O "dia" que o Estúdio pede é o dia da LUPA (Brasília, UTC−3, sem horário de verão desde 2019).
    # A máquina pode estar noutro fuso (BOV06, Boa Vista: UTC−4). Offset fixo de propósito: o
    # Windows não traz a base de fusos (zoneinfo), e o Brasil não muda mais de horário.
    fuso_lupa_horas: int = Field(default=-3, ge=-12, le=14)

    def raizes_efetivas(self) -> list[Path]:
        if self.raizes:
            return [r for r in self.raizes if r.is_dir()]
        if os.name != "nt":
            return []
        candidatas = (Path(f"{letra}:\\") / PADRAO_RAIZ_LEGADO for letra in string.ascii_uppercase)
        return [c for c in candidatas if c.is_dir()]


class AgentLeitor(BaseModel):
    agent: Maquina
    paths: PastasLeitor = Field(default_factory=PastasLeitor)
    legado: Legado = Field(default_factory=Legado)
    security: SecurityConfig
    http: HttpConfig = Field(default_factory=HttpConfig)
    lupa: LupaConfig | None = None


class CanalLegado(BaseModel):
    """Um canal do legado: a pasta onde o SMI grava os blocos dele. `pasta` tem `{data}` no lugar
    do dia (`D:\\Sistema\\ftp\\arquivos\\stream\\{data}\\45195`)."""

    model_config = ConfigDict(extra="ignore")

    id: int = Field(gt=0)
    slug: str = Field(min_length=1, max_length=64)
    kind: SourceKind
    protocol: Literal["pasta_legado"] = "pasta_legado"
    pasta: str = Field(min_length=3)
    id_legado: str | None = None
    tier: Tier = Tier.standard
    archive_profile: str = "copy"
    live: bool = False
    thumbnails: bool = False

    @model_validator(mode="before")
    @classmethod
    def so_pasta_do_legado(cls, dados):
        if isinstance(dados, dict) and dados.get("protocol", "pasta_legado") != "pasta_legado":
            raise ValueError(
                f"canal {dados.get('slug')!r}: o Lupa Leitor só lê pastas do legado "
                f"(protocol=pasta_legado); protocol={dados.get('protocol')!r} é do lupa-recorder."
            )
        return dados

    @field_validator("slug")
    @classmethod
    def slug_valido(cls, v: str) -> str:
        # 0.1.15: a mesma regra do gravador (só ASCII; acento passava e o canal não tocava)
        if not _SLUG_VALIDO.fullmatch(v):
            raise ValueError(f"slug {v!r} inválido — só minúsculas sem acento, números e hífen")
        return v

    @field_validator("pasta")
    @classmethod
    def pasta_com_data(cls, v: str) -> str:
        if "{data}" not in v:
            raise ValueError("a pasta precisa ter {data} no lugar do dia (ex.: ...\\stream\\{data}\\Band)")
        return v

    @property
    def segment_seconds(self) -> int:
        return NOMINAL_S[self.kind]

    def pasta_do_dia(self, dia_iso: str) -> Path:
        return Path(self.pasta.replace("{data}", dia_iso))


class CanaisConfig(BaseModel):
    sources: list[CanalLegado] = Field(default_factory=list)

    @model_validator(mode="after")
    def sem_duplicata(self) -> CanaisConfig:
        for campo in ("id", "slug"):
            valores = [getattr(c, campo) for c in self.sources]
            repetidos = sorted({v for v in valores if valores.count(v) > 1})
            if repetidos:
                raise ValueError(f"{campo}s duplicados em canais.yaml: {repetidos}")
        return self


class ConfigLeitor(BaseModel):
    """Mesma forma da `Config` do gravador (`.agent`, `.channels`) — o núcleo (HTTP, cortes,
    heartbeat, config da Lupa) funciona sem saber que é o leitor."""

    model_config = ConfigDict(arbitrary_types_allowed=True)

    agent: AgentLeitor
    channels: CanaisConfig

    @classmethod
    def load(cls, leitor_path: Path | str, canais_path: Path | str) -> ConfigLeitor:
        leitor_path, canais_path = Path(leitor_path), Path(canais_path)
        if not leitor_path.exists():
            raise ConfigError(f"{leitor_path} não existe — copie leitor.toml.example e ajuste.")
        try:
            agent = AgentLeitor.model_validate(tomllib.loads(leitor_path.read_text(encoding="utf-8")))
        except (ValidationError, tomllib.TOMLDecodeError) as exc:
            raise ConfigError(f"{leitor_path} inválido: {exc}") from exc
        canais = CanaisConfig()
        if canais_path.exists():
            try:
                bruto = yaml.safe_load(canais_path.read_text(encoding="utf-8")) or {}
                canais = CanaisConfig.model_validate(bruto)
            except (ValidationError, yaml.YAMLError) as exc:
                raise ConfigError(f"{canais_path} inválido: {exc}") from exc
        return cls(agent=agent, channels=canais)

    def validate_environment(self) -> list[str]:
        problemas = []
        for nome, caminho in (("system_root", self.agent.paths.system_root), ("data_root", self.agent.paths.data_root)):
            try:
                caminho.mkdir(parents=True, exist_ok=True)
            except OSError as exc:
                problemas.append(f"{nome} ({caminho}): {exc}")
        return problemas
