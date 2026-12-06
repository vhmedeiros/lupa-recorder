import pytest
from pydantic import ValidationError

from lupa_recorder.config import (
    ChannelsConfig,
    Config,
    ConfigError,
    SourceConfig,
    load_agent_config,
    load_channels_config,
)

AGENT_TOML_VALIDO = """
[agent]
name = "recorder-teste-01"

[paths]
data_root = "/mnt/acervo/lupa-recorder"
system_root = "/var/lib/lupa-recorder"

[security]
hmac_secret = "segredo-com-mais-de-16-caracteres"
"""

FONTE_HTTP_VALIDA = {
    "id": 1,
    "slug": "radio-teste",
    "kind": "radio",
    "protocol": "http",
    "url": "http://exemplo.com/stream",
}


def test_carrega_agent_toml_valido(tmp_path):
    caminho = tmp_path / "agent.toml"
    caminho.write_text(AGENT_TOML_VALIDO)

    cfg = load_agent_config(caminho)

    assert cfg.agent.name == "recorder-teste-01"
    assert str(cfg.paths.data_root) == "/mnt/acervo/lupa-recorder"
    assert cfg.retention.watermark_high_data == pytest.approx(0.85)


def test_til_no_caminho_e_expandido(tmp_path, monkeypatch):
    # achado ao vivo (2026-08-28): TOML não expande `~` como o shell — sem o fix,
    # `system_root = "~/x"` vira um caminho literal com o caractere `~` dentro.
    monkeypatch.setenv("HOME", str(tmp_path))
    caminho = tmp_path / "agent.toml"
    caminho.write_text("""
[agent]
name = "x"
[paths]
data_root = "/mnt/acervo/lupa-recorder"
system_root = "~/lupa-recorder/system"
[security]
hmac_secret = "segredo-com-mais-de-16-caracteres"
""")

    cfg = load_agent_config(caminho)

    assert cfg.paths.system_root == tmp_path / "lupa-recorder" / "system"
    assert "~" not in str(cfg.paths.system_root)


def test_agent_toml_inexistente_da_erro_claro(tmp_path):
    with pytest.raises(ConfigError, match="não existe"):
        load_agent_config(tmp_path / "nao-existe.toml")


def test_agent_toml_sem_hmac_secret_falha(tmp_path):
    caminho = tmp_path / "agent.toml"
    caminho.write_text("""
[agent]
name = "x"
[paths]
data_root = "/a"
system_root = "/b"
[security]
hmac_secret = "curto"
""")
    with pytest.raises(ConfigError):
        load_agent_config(caminho)


def test_watermark_low_maior_que_high_falha(tmp_path):
    caminho = tmp_path / "agent.toml"
    caminho.write_text("""
[agent]
name = "x"
[paths]
data_root = "/a"
system_root = "/b"
[retention]
watermark_high_data = 0.5
watermark_low_data = 0.9
[security]
hmac_secret = "segredo-com-mais-de-16-caracteres"
""")
    with pytest.raises(ConfigError, match="watermark_low_data"):
        load_agent_config(caminho)


def test_env_var_sobrescreve_toml(tmp_path, monkeypatch):
    caminho = tmp_path / "agent.toml"
    caminho.write_text(AGENT_TOML_VALIDO)
    monkeypatch.setenv("LUPA_RECORDER_AGENT__NAME", "recorder-via-env")

    cfg = load_agent_config(caminho)

    assert cfg.agent.name == "recorder-via-env"


class TestSourceConfig:
    def test_fonte_valida(self):
        fonte = SourceConfig(**FONTE_HTTP_VALIDA)
        assert fonte.segment_seconds == 240
        assert fonte.archive_profile == "copy"

    @pytest.mark.parametrize("segundos", [250, 700, 1000])
    def test_segment_seconds_precisa_dividir_3600(self, segundos):
        with pytest.raises(ValidationError, match="não divide"):
            SourceConfig(**{**FONTE_HTTP_VALIDA, "segment_seconds": segundos})

    def test_thumbnails_so_em_tv(self):
        with pytest.raises(ValidationError, match="thumbnails"):
            SourceConfig(**{**FONTE_HTTP_VALIDA, "kind": "radio", "thumbnails": True})

    def test_thumbnails_em_tv_ok(self):
        fonte = SourceConfig(
            **{**FONTE_HTTP_VALIDA, "kind": "tv", "protocol": "hls", "thumbnails": True}
        )
        assert fonte.thumbnails is True

    def test_protocol_dvb_rejeitado(self):
        with pytest.raises(ValidationError, match="GRV-01"):
            SourceConfig(**{**FONTE_HTTP_VALIDA, "protocol": "dvb", "url": None})

    def test_url_obrigatoria_fora_de_dvb(self):
        with pytest.raises(ValidationError, match="url é obrigatória"):
            SourceConfig(**{**FONTE_HTTP_VALIDA, "url": None})

    def test_archive_profile_nao_copy_rejeitado(self):
        with pytest.raises(ValidationError, match="não vale pra fonte de rede"):
            SourceConfig(**{**FONTE_HTTP_VALIDA, "archive_profile": "qsv-576p"})

    def test_youtube_exige_resolver_yt_dlp(self):
        with pytest.raises(ValidationError, match="yt_dlp"):
            SourceConfig(
                **{
                    **FONTE_HTTP_VALIDA,
                    "kind": "tv",
                    "protocol": "youtube",
                    "url_resolver": "static",
                }
            )

    def test_slug_invalido_rejeitado(self):
        with pytest.raises(ValidationError, match="slug"):
            SourceConfig(**{**FONTE_HTTP_VALIDA, "slug": "Rádio Teste!"})

    @pytest.mark.parametrize("slug", ["rádio-x", "tv-são-paulo", "canal²", "tv_band", "tv band", "TV-band"])
    def test_slug_so_aceita_ascii_como_as_rotas_do_servidor(self, slug):
        """0.3.26: acento passava (`isalnum()`), e o canal gravava sem tocar no Estúdio."""
        from lupa_recorder.http.app import ROTA_PLAY

        with pytest.raises(ValidationError, match="slug"):
            SourceConfig(**{**FONTE_HTTP_VALIDA, "slug": slug})
        assert SourceConfig(**{**FONTE_HTTP_VALIDA, "slug": "radio-x-2"}).slug == "radio-x-2"
        assert ROTA_PLAY.match("/v1/play/radio-x-2/2026-12-06.m3u8")

    def test_http_refresh_exige_url_refresh_url(self):
        with pytest.raises(ValidationError, match="url_refresh_url"):
            SourceConfig(**{**FONTE_HTTP_VALIDA, "url_resolver": "http_refresh"})

    def test_http_refresh_com_url_refresh_url_ok(self):
        fonte = SourceConfig(
            **{
                **FONTE_HTTP_VALIDA,
                "url_resolver": "http_refresh",
                "url_refresh_url": "https://exemplo.com/api/fresh-url",
            }
        )
        assert fonte.refresh_interval_seconds == 2400

    def test_url_refresh_url_sem_resolver_http_refresh_rejeitado(self):
        with pytest.raises(ValidationError, match="url_refresh_url só faz sentido"):
            SourceConfig(
                **{**FONTE_HTTP_VALIDA, "url_refresh_url": "https://exemplo.com/api/fresh-url"}
            )


class TestChannelsConfig:
    def test_ids_duplicados_rejeitados(self):
        with pytest.raises(ValidationError, match="ids duplicados"):
            ChannelsConfig(
                sources=[
                    FONTE_HTTP_VALIDA,
                    {**FONTE_HTTP_VALIDA, "slug": "outra-fonte"},
                ]
            )

    def test_slugs_duplicados_rejeitados(self):
        with pytest.raises(ValidationError, match="slugs duplicados"):
            ChannelsConfig(
                sources=[
                    FONTE_HTTP_VALIDA,
                    {**FONTE_HTTP_VALIDA, "id": 2},
                ]
            )

    def test_lista_vazia_ok(self):
        assert ChannelsConfig(sources=[]).sources == []


def test_load_channels_config_arquivo_yaml(tmp_path):
    caminho = tmp_path / "channels.yaml"
    caminho.write_text("""
sources:
  - id: 1
    slug: radio-teste
    kind: radio
    protocol: http
    url: "http://exemplo.com/stream"
""")
    cfg = load_channels_config(caminho)
    assert len(cfg.sources) == 1
    assert cfg.sources[0].slug == "radio-teste"


def test_load_channels_config_inexistente_da_erro_claro(tmp_path):
    with pytest.raises(ConfigError, match="não existe"):
        load_channels_config(tmp_path / "nao-existe.yaml")


def test_config_validate_environment_acusa_data_root_ausente(tmp_path):
    agent_toml = tmp_path / "agent.toml"
    agent_toml.write_text(f"""
[agent]
name = "x"
[paths]
data_root = "{tmp_path / "nao-existe-data"}"
system_root = "{tmp_path}"
[security]
hmac_secret = "segredo-com-mais-de-16-caracteres"
""")
    channels_yaml = tmp_path / "channels.yaml"
    channels_yaml.write_text("sources: []")

    cfg = Config.load(agent_toml, channels_yaml)
    problemas = cfg.validate_environment()

    assert any("data_root" in p for p in problemas)


def test_config_validate_environment_ok(tmp_path):
    agent_toml = tmp_path / "agent.toml"
    agent_toml.write_text(f"""
[agent]
name = "x"
[paths]
data_root = "{tmp_path}"
system_root = "{tmp_path}"
[security]
hmac_secret = "segredo-com-mais-de-16-caracteres"
""")
    channels_yaml = tmp_path / "channels.yaml"
    channels_yaml.write_text("sources: []")

    cfg = Config.load(agent_toml, channels_yaml)

    assert cfg.validate_environment() == []


def test_partida_tolerante_deixa_de_fora_so_o_canal_errado(tmp_path):
    """0.3.12: um canal errado no channels.yaml não impede a máquina de ligar e gravar os outros."""
    from lupa_recorder.config import carregar_canais_tolerante

    caminho = tmp_path / "channels.yaml"
    caminho.write_text(
        "sources:\n"
        "  - {id: 1, slug: radio-a, kind: radio, protocol: http, url: 'http://x/a'}\n"
        "  - {id: 2, slug: radio-b, kind: radio, protocol: http}\n"
    )
    canais, erros = carregar_canais_tolerante(caminho)
    assert [c.slug for c in canais.sources] == ["radio-a"]
    assert len(erros) == 1 and erros[0].startswith("radio-b: ")
    caminho.write_text("sources: []\n")
    assert carregar_canais_tolerante(caminho) == (canais.__class__(sources=[]), [])


def test_leitor_tambem_valida_canal_por_canal():
    from lupa_leitor.config import CanaisConfig
    from lupa_recorder.config import validar_canais

    canais, erros = validar_canais(
        [{"id": 1, "slug": "tv-a", "kind": "tv", "protocol": "pasta_legado", "pasta": "D:/x/{data}/a"},
         {"id": 2, "slug": "tv-b", "kind": "tv", "protocol": "hls", "url": "http://x"}],
        modelo=CanaisConfig,
    )
    assert isinstance(canais, CanaisConfig) and [c.slug for c in canais.sources] == ["tv-a"]
    assert erros[0].startswith("tv-b: ")  # o leitor recusa origem de gravação
