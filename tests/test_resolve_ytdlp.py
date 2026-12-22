"""Linha de comando do yt-dlp — achado de campo 01/12/2026 (deno fora do PATH do systemd)."""

from __future__ import annotations

import pytest

from lupa_recorder.resolve.base import ResolveError
from lupa_recorder.resolve.ytdlp import (
    TENTATIVAS_MESMA_VERSAO,
    comando_base_ytdlp,
    diferenca_de_versao,
    resolve_youtube_urls_sync,
    ultimo_pedaco,
)


def test_passa_o_deno_do_venv_explicito():
    achados = {"yt-dlp": "/opt/r/bin/yt-dlp", "deno": "/opt/r/bin/deno"}
    assert comando_base_ytdlp(achar=achados.get) == [
        "/opt/r/bin/yt-dlp",
        "--no-update",
        "--js-runtimes",
        "deno:/opt/r/bin/deno",
    ]


def test_sem_deno_ainda_tenta_sem_runtime():
    assert comando_base_ytdlp(achar={"yt-dlp": "/usr/bin/yt-dlp"}.get) == [
        "/usr/bin/yt-dlp",
        "--no-update",
    ]


def test_sem_ytdlp_e_erro_claro():
    with pytest.raises(ResolveError, match="yt-dlp não encontrado"):
        comando_base_ytdlp(achar=lambda _: None)


# ── só ao vivo (E1 do plano de renovação de link, 20/12/2026) ──


class _Saida:
    def __init__(self, stdout: str):
        self.stdout = stdout


def _rodar_devolvendo(*saidas: str):
    chamadas: list[list[str]] = []
    fila = list(saidas)

    def rodar(cmd, **_kwargs):
        chamadas.append(cmd)
        return _Saida(fila.pop(0))

    rodar.chamadas = chamadas
    return rodar


@pytest.fixture
def ytdlp_achado(monkeypatch):
    monkeypatch.setattr("lupa_recorder.resolve.ytdlp.comando_base_ytdlp", lambda: ["/r/bin/yt-dlp", "--no-update"])


def test_live_ao_vivo_devolve_video_e_audio_de_uma_chamada_so(ytdlp_achado):
    rodar = _rodar_devolvendo("is_live\nhttps://v/video.m3u8\nhttps://v/audio.m3u8\n")
    assert resolve_youtube_urls_sync("https://www.youtube.com/@SBT/live", "480p", rodar=rodar) == (
        "https://v/video.m3u8",
        "https://v/audio.m3u8",
    )
    assert len(rodar.chamadas) == 1  # 0.3.38: duas chamadas podiam pegar versões diferentes da live
    cmd = rodar.chamadas[0]
    assert cmd[cmd.index("-f") + 1] == "bestvideo[height<=480]+bestaudio"
    assert cmd[-7:-1] == [
        "-O", "live_status", "-O", "%(requested_formats.0.url)s", "-O", "%(requested_formats.1.url)s",
    ]


def test_formato_combinado_sem_os_dois_links_e_erro(ytdlp_achado):
    # `-O url` de um formato combinado sai "NA": não pode virar link
    with pytest.raises(ResolveError, match="live fora do ar"):
        resolve_youtube_urls_sync("https://www.youtube.com/@SBT/live", rodar=_rodar_devolvendo("is_live\nNA\n"))


@pytest.mark.parametrize(
    ("situacao", "trecho"),
    [
        ("not_live", "vídeo gravado"),
        ("is_upcoming", "agendada"),
        ("was_live", "já acabou"),
        ("post_live", "acabou há pouco"),
        ("outra_coisa", "'outra_coisa'"),
    ],
)
def test_o_que_nao_esta_ao_vivo_e_recusado_com_o_motivo(ytdlp_achado, situacao, trecho):
    rodar = _rodar_devolvendo(f"{situacao}\nhttps://v/video.mp4\n")
    with pytest.raises(ResolveError, match="não está ao vivo agora") as erro:
        resolve_youtube_urls_sync("https://www.youtube.com/watch?v=abc", rodar=rodar)
    assert trecho in str(erro.value)
    assert len(rodar.chamadas) == 1


def test_saida_vazia_e_erro_de_live_fora_do_ar(ytdlp_achado):
    with pytest.raises(ResolveError, match="live fora do ar"):
        resolve_youtube_urls_sync("https://www.youtube.com/@SBT/live", rodar=_rodar_devolvendo(""))


# ── a mesma versão da live (0.3.38, 22/12/2026) ──

VIDEO_YT = "https://manifest.googlevideo.com/api/manifest/hls_playlist/itag/232/playlist/index.m3u8"
AUDIO_YT = "https://manifest.googlevideo.com/api/manifest/hls_playlist/itag/234/playlist/index.m3u8"


def _lista(primeiro: int, n: int = 6) -> str:
    linhas = ["#EXTM3U", "#EXT-X-VERSION:3", "#EXT-X-TARGETDURATION:5", f"#EXT-X-MEDIA-SEQUENCE:{primeiro}"]
    for k in range(n):
        linhas += ["#EXTINF:5.0,", f"https://rr1---sn.googlevideo.com/videoplayback/sq/{primeiro + k}/goap/x"]
    return "\n".join(linhas) + "\n"


def test_ultimo_pedaco_da_lista():
    assert ultimo_pedaco(_lista(236336)) == 236341
    assert ultimo_pedaco("#EXTM3U\n#EXT-X-MEDIA-SEQUENCE:10\n") is None
    assert ultimo_pedaco("#EXTM3U\nhttps://x/1.ts\n") is None


def _baixar(listas: dict[str, list[str]]):
    pedidos: list[str] = []

    def baixar(url):
        pedidos.append(url)
        return listas[url].pop(0)

    baixar.pedidos = pedidos
    return baixar


def test_versoes_diferentes_pedem_de_novo_ate_acertar(ytdlp_achado, caplog):
    # o caso do SBT: o vídeo veio da versão com números 7 abaixo; a 2ª chamada acerta
    saida = f"is_live\n{VIDEO_YT}\n{AUDIO_YT}\n"
    rodar = _rodar_devolvendo(saida, saida)
    baixar = _baixar({VIDEO_YT: [_lista(236321), _lista(236328)], AUDIO_YT: [_lista(236328), _lista(236328)]})
    with caplog.at_level("WARNING"):
        par = resolve_youtube_urls_sync("https://www.youtube.com/@SBT/live", rodar=rodar, baixar=baixar)
    assert par == (VIDEO_YT, AUDIO_YT)
    assert len(rodar.chamadas) == 2
    assert "+7 pedaços" in caplog.text
    assert "googlevideo" not in caplog.text  # link nunca vai para o log


def test_um_pedaco_de_folga_passa(ytdlp_achado):
    rodar = _rodar_devolvendo(f"is_live\n{VIDEO_YT}\n{AUDIO_YT}\n")
    baixar = _baixar({VIDEO_YT: [_lista(100)], AUDIO_YT: [_lista(101)]})
    resolve_youtube_urls_sync("https://www.youtube.com/@SBT/live", rodar=rodar, baixar=baixar)
    assert len(rodar.chamadas) == 1


def test_sempre_desencontrado_e_erro_sem_link(ytdlp_achado):
    saida = f"is_live\n{VIDEO_YT}\n{AUDIO_YT}\n"
    rodar = _rodar_devolvendo(*[saida] * TENTATIVAS_MESMA_VERSAO)
    baixar = _baixar({
        VIDEO_YT: [_lista(100)] * TENTATIVAS_MESMA_VERSAO,
        AUDIO_YT: [_lista(108)] * TENTATIVAS_MESMA_VERSAO,
    })
    with pytest.raises(ResolveError, match="versões diferentes") as erro:
        resolve_youtube_urls_sync("https://www.youtube.com/@SBT/live", rodar=rodar, baixar=baixar)
    assert "+8 pedaços" in str(erro.value)
    assert "googlevideo" not in str(erro.value)
    assert len(rodar.chamadas) == TENTATIVAS_MESMA_VERSAO


def test_lista_que_nao_abre_nao_reprova_o_par(ytdlp_achado):
    def baixar(_url):
        raise OSError("rede caiu")

    rodar = _rodar_devolvendo(f"is_live\n{VIDEO_YT}\n{AUDIO_YT}\n")
    assert resolve_youtube_urls_sync("https://x/@SBT/live", rodar=rodar, baixar=baixar) == (VIDEO_YT, AUDIO_YT)


def test_fora_do_youtube_nao_confere_listas():
    # Dailymotion (CNT): a numeração das listas de vídeo e áudio não é a mesma régua
    def baixar(_url):
        raise AssertionError("não devia baixar")

    assert diferenca_de_versao("https://live2.dmcdn.net/v.m3u8", "https://live2.dmcdn.net/a.m3u8", baixar=baixar) is None
