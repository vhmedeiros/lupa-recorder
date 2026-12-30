"""Gerente de fontes: sobe, para e troca a configuração de UMA fonte sem tocar nas outras.

Por que existe (pedido de 01/12/2026): a configuração passa a vir da Lupa (sync/config_remota.py)
e "quando uma rádio cai e tenho que trocar o link, isso não pode afetar os outros canais". Antes,
o `run` montava a lista de supervisores uma vez no boot — qualquer mudança exigia reiniciar o
serviço inteiro (todas as fontes ~10 s sem gravar).

Cada fonte tem o próprio `asyncio.Event` de parada; o `stop_event` global (SIGTERM) para todas.
`aplicar(novas)` compara fonte a fonte (`SourceConfig` é comparável por valor):
- nova → `recover` + sobe;
- removida → para (o acervo dela continua no disco e expira pelo GC normalmente — o tier
  dela fica no mapa do GC);
- alterada → para e sobe de novo com a config nova;
- igual → não é tocada.
"""

from __future__ import annotations

import asyncio
import functools
import logging
import sqlite3
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

from lupa_recorder.capture.supervisor import SourceSupervisor
from lupa_recorder.catalog.recover import registrar_recover, remuxar_orfaos
from lupa_recorder.config import SourceConfig, SourceKind, Tier, UrlResolver

logger = logging.getLogger(__name__)

PRAZO_PARADA_S = 30


@dataclass
class _Ativa:
    fonte: SourceConfig
    supervisor: SourceSupervisor
    parar: asyncio.Event
    tarefa: asyncio.Task


@dataclass
class Mudancas:
    adicionadas: list[str] = field(default_factory=list)
    removidas: list[str] = field(default_factory=list)
    alteradas: list[str] = field(default_factory=list)

    @property
    def vazia(self) -> bool:
        return not (self.adicionadas or self.removidas or self.alteradas)


class GerenteDeFontes:
    def __init__(
        self,
        data_root: Path,
        catalog_conn: sqlite3.Connection,
        system_root: Path,
        live_root: Path | None,
        *,
        tier_por_fonte: dict[str, Tier],
        slugs_tv: list[str],
        slugs_miniaturas: list[str] | None = None,
        criar_supervisor: Callable[..., SourceSupervisor] = SourceSupervisor,
        avisar_link: Callable[[str, str, str], Awaitable] | None = None,
    ):
        self.data_root = data_root
        self.catalog_conn = catalog_conn
        self.system_root = system_root
        self.live_root = live_root
        # Estruturas compartilhadas com os laços de GC e miniaturas: mutadas NO LUGAR, eles
        # releem a cada ciclo.
        self.tier_por_fonte = tier_por_fonte
        self.slugs_tv = slugs_tv
        # 0.3.23: só as TVs com a opção "Miniaturas" ligada (antes, toda TV gerava)
        self.slugs_miniaturas = slugs_miniaturas if slugs_miniaturas is not None else []
        self._criar = criar_supervisor
        # 0.3.35 (E4b): plano B trocou o link de uma rádio → avisa a Lupa (`sync/link_novo.py`)
        self._avisar_link = avisar_link
        self._avisos: set[asyncio.Task] = set()
        self._ativas: dict[str, _Ativa] = {}
        self._lock = asyncio.Lock()

    # ── leitura ──

    def estados(self) -> dict[str, str]:
        return {slug: str(a.supervisor.estado) for slug, a in self._ativas.items()}

    def rodando_desde(self) -> dict[str, str]:
        """Desde quando cada canal grava sem cair (0.3.48), em ISO com fuso; canal parado fica de fora."""
        return {
            slug: datetime.fromtimestamp(a.supervisor.rodando_desde).astimezone().isoformat(timespec="seconds")
            for slug, a in self._ativas.items()
            if a.supervisor.rodando_desde is not None
        }

    def avisos(self) -> dict[str, dict]:
        """Último aviso do ffmpeg de cada canal (0.3.9), já sem link."""
        return {slug: a.supervisor.ultimo_aviso for slug, a in self._ativas.items() if a.supervisor.ultimo_aviso}

    def links(self) -> dict[str, dict]:
        """Situação do link de cada canal renovável (0.3.32): quando renovou, a próxima, falhas.
        Nunca o link."""
        return {
            slug: a.supervisor.situacao_link.para_heartbeat()
            for slug, a in self._ativas.items()
            if a.supervisor.situacao_link is not None
        }

    @property
    def fontes(self) -> list[SourceConfig]:
        return [a.fonte for a in self._ativas.values()]

    # ── ciclo de vida de uma fonte ──

    async def _recuperar(self, slug: str) -> None:
        """Recover antes de a fonte subir. O ffmpeg roda numa thread (não trava a vigilância dos
        outros canais) e nenhuma falha aqui impede o canal de gravar."""
        try:
            itens = await asyncio.to_thread(remuxar_orfaos, self.data_root, slug)
            resultado = registrar_recover(self.catalog_conn, slug, itens)
        except Exception:
            logger.exception("%s: recover falhou — o canal sobe assim mesmo", slug)
            return
        if resultado.recuperados or resultado.falhas:
            logger.info(
                "%s: recover — %d recuperado(s), %d com falha (arquivo mantido)",
                slug, len(resultado.recuperados), len(resultado.falhas),
            )

    def _link_trocado(self, slug: str, fonte: SourceConfig, anterior: str, motivo: str, fixo: bool) -> None:
        """O plano B achou o link novo (supervisor já grava com ele). A cópia daqui também troca: assim a
        config que a Lupa devolve com o link novo chega sem diferença, e o canal não reinicia de novo."""
        ativa = self._ativas.get(slug)
        if ativa is not None:
            ativa.fonte = fonte
        if not fixo or self._avisar_link is None or not fonte.url:
            return  # com token: não vira link fixo na Lupa
        tarefa = asyncio.ensure_future(self._avisar_link(slug, fonte.url, motivo))
        self._avisos.add(tarefa)
        tarefa.add_done_callback(self._avisos.discard)

    async def _subir(self, fonte: SourceConfig) -> None:
        await self._recuperar(fonte.slug)
        extras = {}
        # o canal do lupa-leitor (pasta do legado) não tem link: nem `url_resolver` nem `pagina_url`
        if getattr(fonte, "url_resolver", None) == UrlResolver.static and fonte.pagina_url:
            extras["ao_trocar_link"] = functools.partial(self._link_trocado, fonte.slug)
        sup = self._criar(
            fonte,
            self.data_root,
            catalog_conn=self.catalog_conn,
            system_root=self.system_root,
            live_root=self.live_root,
            **extras,
        )
        parar = asyncio.Event()
        tarefa = asyncio.create_task(sup.run_forever(parar), name=f"fonte:{fonte.slug}")
        self._ativas[fonte.slug] = _Ativa(fonte, sup, parar, tarefa)
        self.tier_por_fonte[fonte.slug] = fonte.tier
        if fonte.kind == SourceKind.tv and fonte.slug not in self.slugs_tv:
            self.slugs_tv.append(fonte.slug)
        if fonte.kind != SourceKind.tv and fonte.slug in self.slugs_tv:
            self.slugs_tv.remove(fonte.slug)
        quer_miniaturas = fonte.kind == SourceKind.tv and fonte.thumbnails
        if quer_miniaturas and fonte.slug not in self.slugs_miniaturas:
            self.slugs_miniaturas.append(fonte.slug)
        if not quer_miniaturas and fonte.slug in self.slugs_miniaturas:
            self.slugs_miniaturas.remove(fonte.slug)
        logger.info("iniciando %s (%s)", fonte.slug, fonte.protocol)

    async def _parar(self, slug: str) -> None:
        ativa = self._ativas.pop(slug, None)
        if ativa is None:
            return
        ativa.parar.set()
        try:
            await asyncio.wait_for(ativa.tarefa, timeout=PRAZO_PARADA_S)
        except TimeoutError:
            logger.error("%s: não parou em %ds — cancelando", slug, PRAZO_PARADA_S)
            ativa.tarefa.cancel()
        except Exception:  # o supervisor já trata as próprias falhas; aqui só não pode vazar
            logger.exception("%s: erro ao parar", slug)
        if slug in self.slugs_tv:
            self.slugs_tv.remove(slug)
        if slug in self.slugs_miniaturas:
            self.slugs_miniaturas.remove(slug)
        # tier fica no mapa: o acervo da fonte removida expira pelo GC normalmente
        logger.info("parado %s", slug)

    # ── API ──

    async def aplicar(self, novas: list[SourceConfig]) -> Mudancas:
        """Leva as fontes ativas ao estado `novas`, mexendo só no que mudou."""
        async with self._lock:
            mudancas = Mudancas()
            por_slug = {f.slug: f for f in novas}
            for slug in list(self._ativas):
                if slug not in por_slug:
                    await self._parar(slug)
                    mudancas.removidas.append(slug)
            subir: list[SourceConfig] = []
            for slug, fonte in por_slug.items():
                atual = self._ativas.get(slug)
                if atual is None:
                    subir.append(fonte)
                    mudancas.adicionadas.append(slug)
                elif atual.fonte != fonte:
                    await self._parar(slug)
                    subir.append(fonte)
                    mudancas.alteradas.append(slug)
            # juntos: o recover demorado de um canal não atrasa a gravação dos outros
            await asyncio.gather(*(self._subir(fonte) for fonte in subir))
            return mudancas

    async def rodar(self, iniciais: list[SourceConfig], stop_event: asyncio.Event) -> None:
        """Sobe as fontes iniciais e, no `stop_event` global, para todas."""
        await self.aplicar(iniciais)
        await stop_event.wait()
        async with self._lock:
            for slug in list(self._ativas):
                self._ativas[slug].parar.set()
            await asyncio.gather(*(self._parar(s) for s in list(self._ativas)))
