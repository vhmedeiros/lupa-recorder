"""Resumo de cobertura de um dia — `GET /v1/day/{fonte}/{data}.json` (MVP de 20/12/2026).

É o que o Estúdio usa pra desenhar a barra do dia e a filmstrip: onde há gravação (`runs`),
onde há buraco (`gaps`) e quanto do dia está coberto. No plano v9.1 isso viria do
`CaptureDay` na Lupa (sync de segmentos); no MVP o agente calcula direto do catálogo — a
barra só fica indisponível com o gravador offline, e aí o player também está.

Geração pura, sem I/O (mesma disciplina de `playlist.py`).
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta

from lupa_recorder.http.playlist import TOLERANCIA_S


@dataclass
class TrechoSegmento:
    started_at: datetime
    duration_ms: int | None
    partial: bool = False


def resumir_dia(
    trechos: list[TrechoSegmento],
    *,
    segment_seconds: int,
    agora: datetime | None = None,
    tolerancia_s: float = TOLERANCIA_S,
) -> dict:
    """`runs` = intervalos contínuos de gravação; `gaps` = buracos entre eles. Dois
    segmentos são contínuos se o próximo começa até `tolerancia_s` depois do fim do anterior.
    Sem `duration_ms` (segmento ainda sem medida), vale o nominal — e o último segmento do
    dia corrente cobre só até `agora`."""
    ordenados = sorted(trechos, key=lambda t: t.started_at)
    runs: list[list[datetime]] = []
    parciais: list[str] = []
    coberto = 0.0
    for i, t in enumerate(ordenados):
        dur = t.duration_ms / 1000 if t.duration_ms else float(segment_seconds)
        fim = t.started_at + timedelta(seconds=dur)
        if agora is not None and i == len(ordenados) - 1 and fim > agora:
            fim = max(t.started_at, agora)
        coberto += (fim - t.started_at).total_seconds()
        if t.partial:
            parciais.append(t.started_at.isoformat(timespec="seconds"))
        if runs and (t.started_at - runs[-1][1]).total_seconds() <= tolerancia_s:
            runs[-1][1] = max(runs[-1][1], fim)
        else:
            runs.append([t.started_at, fim])

    gaps = [
        {"inicio": a[1].isoformat(timespec="seconds"), "fim": b[0].isoformat(timespec="seconds")}
        for a, b in zip(runs, runs[1:], strict=False)
    ]
    return {
        "segmentos": len(ordenados),
        "coberto_s": round(coberto),
        "runs": [
            {"inicio": a.isoformat(timespec="seconds"), "fim": b.isoformat(timespec="seconds")}
            for a, b in runs
        ],
        "gaps": gaps,
        "parciais": parciais,
        "ultimo_fim": runs[-1][1].isoformat(timespec="seconds") if runs else None,
    }
