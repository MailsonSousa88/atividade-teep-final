"""Testes do coletor. Nenhum deles acessa a internet."""

import codecs
import csv
import json
import logging
from collections.abc import Callable
from pathlib import Path

import httpx
import pytest
from pydantic import ValidationError
from selenium.common.exceptions import TimeoutException, WebDriverException

import coletor_ies_piaui as coletor
from coletor_ies_piaui import (
    PORTAIS,
    LimitadorDeTaxa,
    Portal,
    PublicacaoIES,
    VerificadorRobots,
    coletar_com_selenium,
    coletar_estatico,
    coletar_portal,
    coletar_todos,
    criar_cliente,
    exportar_csv,
    exportar_json,
    extrair_publicacoes,
)

FIXTURES = Path(__file__).parent / "fixtures"
PORTAL = {portal.sigla: portal for portal in PORTAIS}

# ---------------------------------------------------------------- modelo


def publicacao(**campos: object) -> PublicacaoIES:
    base = {"instituicao": "UFPI", "titulo": "Edital", "url": "https://ufpi.br/x"}
    return PublicacaoIES(**{**base, **campos})


def test_modelo_remove_espacos_sobrando() -> None:
    item = publicacao(titulo="\n   MESTRADO:  RAFAEL   ", resumo="   ", data=" 09/12/2026 ")
    assert item.titulo == "MESTRADO: RAFAEL"
    assert item.resumo is None
    assert item.data == "09/12/2026"


@pytest.mark.parametrize(
    "campos",
    [
        {"titulo": "   "},
        {"url": ""},
        {"url": "/noticias/relativa"},
        {"instituicao": "USP"},
    ],
)
def test_modelo_rejeita_dados_invalidos(campos: dict[str, str]) -> None:
    with pytest.raises(ValidationError):
        publicacao(**campos)


# ---------------------------------------------------------------- rate limiting


class RelogioFalso:
    def __init__(self) -> None:
        self.agora = 100.0
        self.esperas: list[float] = []

    def ler(self) -> float:
        return self.agora

    def dormir(self, segundos: float) -> None:
        self.esperas.append(segundos)
        self.agora += segundos


def criar_limitador(relogio: RelogioFalso) -> LimitadorDeTaxa:
    return LimitadorDeTaxa(2.0, relogio=relogio.ler, dormir=relogio.dormir)


def test_limitador_espera_apenas_no_mesmo_dominio() -> None:
    relogio = RelogioFalso()
    limitador = criar_limitador(relogio)
    limitador.aguardar("https://ufpi.br/robots.txt")
    limitador.aguardar("https://uespi.br/robots.txt")
    assert relogio.esperas == []
    limitador.aguardar("https://ufpi.br/noticias")
    assert relogio.esperas == [2.0]


# ---------------------------------------------------------------- robots.txt (CT-02)


def criar_verificador(
    responder: Callable[[httpx.Request], httpx.Response],
    relogio: RelogioFalso | None = None,
) -> VerificadorRobots:
    cliente = httpx.Client(transport=httpx.MockTransport(responder))
    return VerificadorRobots(cliente, criar_limitador(relogio or RelogioFalso()))


def com_robots(texto: str) -> Callable[[httpx.Request], httpx.Response]:
    return lambda requisicao: httpx.Response(200, text=texto)


def test_robots_bloqueia_rota_e_registra_em_log(caplog: pytest.LogCaptureFixture) -> None:
    verificador = criar_verificador(com_robots("User-agent: *\nDisallow: /privado/\n"))
    with caplog.at_level(logging.INFO):
        assert verificador.permitido("https://ufpi.br/noticias")
        assert not verificador.permitido("https://ufpi.br/privado/x")
    assert "permitido" in caplog.text
    assert "BLOQUEADO" in caplog.text
    with caplog.at_level(logging.INFO):
        verificador.permitido("https://ufpi.br/noticias")
    assert caplog.text.count("https://ufpi.br/noticias permitido") == 1


def test_robots_considera_blocos_curinga_repetidos() -> None:
    texto = (
        "User-agent: *\nDisallow: /wp-admin/\nAllow: /wp-admin/admin-ajax.php\n\n"
        "User-agent: *\nDisallow: /ngg_tag/\n"
    )
    verificador = criar_verificador(com_robots(texto))
    assert not verificador.permitido("https://uespi.br/ngg_tag/x")
    assert not verificador.permitido("https://uespi.br/wp-admin/")
    assert verificador.permitido("https://uespi.br/uespi/")


def test_robots_disallow_vazio_libera_tudo() -> None:
    texto = "User-agent: *\nDisallow:\n\nUser-Agent: Googlebot\nDisallow: /form\n"
    assert criar_verificador(com_robots(texto)).permitido("https://www.ifpi.edu.br/noticias")


@pytest.mark.parametrize(
    ("status", "esperado"),
    [(404, True), (401, False), (403, False), (429, False), (500, False), (503, False)],
)
def test_robots_conforme_status(status: int, esperado: bool) -> None:
    verificador = criar_verificador(lambda requisicao: httpx.Response(status))
    assert verificador.permitido("https://ufpi.br/noticias") is esperado


def test_robots_com_timeout_nao_coleta() -> None:
    def estourar(requisicao: httpx.Request) -> httpx.Response:
        raise httpx.ConnectTimeout("demorou", request=requisicao)

    assert not criar_verificador(estourar).permitido("https://ufpi.br/noticias")


def test_robots_e_consultado_uma_vez_com_user_agent_e_timeout() -> None:
    requisicoes: list[httpx.Request] = []

    def responder(requisicao: httpx.Request) -> httpx.Response:
        requisicoes.append(requisicao)
        return httpx.Response(200, text="")

    verificador = criar_verificador(responder)
    verificador.permitido("https://ufpi.br/a")
    verificador.permitido("https://ufpi.br/b")

    assert len(requisicoes) == 1
    assert requisicoes[0].headers["User-Agent"].startswith("MonitorAcademicoIESPiaui")
    assert requisicoes[0].extensions["timeout"]["read"] == 15.0


def test_rate_limiting_respeita_crawl_delay() -> None:
    relogio = RelogioFalso()
    verificador = criar_verificador(com_robots("User-agent: *\nCrawl-delay: 7\n"), relogio)
    verificador.permitido("https://ufpi.br/noticias")
    verificador.aguardar_vez("https://ufpi.br/noticias")
    assert relogio.esperas == [7.0]


# ---------------------------------------------------------------- coleta estática (CT-01)


def ler_fixture(portal: Portal) -> str:
    return (FIXTURES / f"{portal.sigla.lower()}.html").read_text(encoding="utf-8")


@pytest.mark.parametrize(
    ("sigla", "titulo", "url", "data"),
    [
        (
            "UFPI",
            "Inaugurado espaço de identificação na UFPI",
            "https://ufpi.br/ultimas-noticias-ufpi/1-primeira",
            "09/12/2026 17:06",
        ),
        ("UESPI", "Oficina sobre escrita científica", "https://uespi.br/oficina/", "9 de dezembro de 2026"),
        ("IFPI", "IFPI prorroga inscrições", "https://www.ifpi.edu.br/noticias/prorroga", "09/12/2026"),
    ],
)
def test_extrai_publicacoes_de_cada_portal(sigla: str, titulo: str, url: str, data: str) -> None:
    portal = PORTAL[sigla]
    itens = extrair_publicacoes(ler_fixture(portal), portal, portal.url)
    assert len(itens) == 2
    assert (itens[0].titulo, str(itens[0].url), itens[0].data) == (titulo, url, data)
    assert (itens[0].resumo is not None) is (sigla == "UESPI")


def bloco_ufpi(href: str, titulo: str = "Notícia") -> str:
    return f'<div class="blog-item"><h2 itemprop="name"><a href="{href}">{titulo}</a></h2></div>'


def test_extracao_descarta_invalidos_e_repetidos() -> None:
    html = "".join(
        [
            bloco_ufpi(""),
            bloco_ufpi("javascript:void(0)"),
            bloco_ufpi("/sem-titulo", "  "),
            bloco_ufpi("/a"),
            bloco_ufpi("/a"),
            bloco_ufpi("/b"),
        ]
    )
    itens = extrair_publicacoes(html, PORTAL["UFPI"], PORTAL["UFPI"].url)
    assert [str(item.url) for item in itens] == ["https://ufpi.br/a", "https://ufpi.br/b"]


def test_extracao_respeita_o_limite() -> None:
    html = "".join(bloco_ufpi(f"/n{i}") for i in range(30))
    assert len(extrair_publicacoes(html, PORTAL["UFPI"], PORTAL["UFPI"].url)) == 10


def test_cliente_com_timeout_redirect_e_user_agent() -> None:
    with criar_cliente() as cliente:
        assert cliente.timeout == httpx.Timeout(15.0)
        assert cliente.follow_redirects
        assert cliente.headers["User-Agent"].startswith("MonitorAcademicoIESPiaui")


def test_rota_bloqueada_nao_e_requisitada() -> None:
    caminhos: list[str] = []

    def responder(requisicao: httpx.Request) -> httpx.Response:
        caminhos.append(requisicao.url.path)
        return httpx.Response(200, text="User-agent: *\nDisallow: /\n")

    verificador = criar_verificador(responder)
    assert coletar_estatico(verificador.cliente, verificador, PORTAL["UFPI"]) == []
    assert caminhos == ["/robots.txt"]


def test_erro_http_500_na_pagina_e_propagado() -> None:
    def responder(requisicao: httpx.Request) -> httpx.Response:
        return httpx.Response(404 if requisicao.url.path == "/robots.txt" else 500)

    verificador = criar_verificador(responder)
    with pytest.raises(httpx.HTTPStatusError):
        coletar_estatico(verificador.cliente, verificador, PORTAL["UFPI"])


# ---------------------------------------------------------------- fallback dinâmico (CT-04)


class DriverFalso:
    """Substitui o Chrome: devolve um HTML pronto e anota o que foi chamado."""

    def __init__(self, html: str = "", erro: Exception | None = None) -> None:
        self.page_source = html
        self.erro = erro
        self.current_url = ""
        self.encerrado = False

    def set_page_load_timeout(self, segundos: float) -> None:
        self.timeout = segundos

    def get(self, url: str) -> None:
        if self.erro:
            raise self.erro
        self.current_url = url

    def find_elements(self, por: str, seletor: str) -> list[object]:
        return coletor.BeautifulSoup(self.page_source, "html.parser").select(seletor)

    def quit(self) -> None:
        self.encerrado = True


def sem_robots(requisicao: httpx.Request) -> httpx.Response:
    """robots.txt inexistente e página sem nenhuma notícia."""
    if requisicao.url.path == "/robots.txt":
        return httpx.Response(404)
    return httpx.Response(200, text="<div id='app'></div>")


def test_selenium_extrai_e_encerra_o_navegador() -> None:
    portal = PORTAL["IFPI"]
    driver = DriverFalso(ler_fixture(portal))
    itens = coletar_com_selenium(criar_verificador(sem_robots), portal, lambda: driver)
    assert len(itens) == 2
    assert driver.encerrado
    assert driver.timeout == 15.0


def test_selenium_encerra_o_navegador_quando_da_erro() -> None:
    driver = DriverFalso(erro=WebDriverException("caiu"))
    with pytest.raises(WebDriverException):
        coletar_com_selenium(criar_verificador(sem_robots), PORTAL["IFPI"], lambda: driver)
    assert driver.encerrado


def test_selenium_encerra_o_navegador_quando_a_espera_estoura(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    verificador = criar_verificador(sem_robots)
    monkeypatch.setattr(coletor, "TIMEOUT", 0)
    driver = DriverFalso("<div></div>")
    with pytest.raises(TimeoutException):
        coletar_com_selenium(verificador, PORTAL["IFPI"], lambda: driver)
    assert driver.encerrado


def test_driver_usa_headless_novo(monkeypatch: pytest.MonkeyPatch) -> None:
    recebido: dict[str, object] = {}
    monkeypatch.setattr(coletor.webdriver, "Chrome", lambda options: recebido.update(o=options))
    coletor.criar_driver()
    assert "--headless=new" in recebido["o"].arguments


@pytest.fixture
def selenium_falso(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    chamados: list[str] = []

    def falso(verificador: VerificadorRobots, portal: Portal) -> list[PublicacaoIES]:
        chamados.append(portal.sigla)
        return [publicacao(titulo="via selenium")]

    monkeypatch.setattr(coletor, "coletar_com_selenium", falso)
    return chamados


def test_pagina_sem_resultados_aciona_selenium(selenium_falso: list[str]) -> None:
    verificador = criar_verificador(sem_robots)
    itens = coletar_portal(verificador.cliente, verificador, PORTAL["UFPI"])
    assert selenium_falso == ["UFPI"]
    assert itens[0].titulo == "via selenium"


def test_pagina_com_resultados_nao_aciona_selenium(selenium_falso: list[str]) -> None:
    portal = PORTAL["UFPI"]
    verificador = criar_verificador(
        lambda requisicao: httpx.Response(404)
        if requisicao.url.path == "/robots.txt"
        else httpx.Response(200, text=ler_fixture(portal))
    )
    assert len(coletar_portal(verificador.cliente, verificador, portal)) == 2
    assert selenium_falso == []


def test_rota_bloqueada_nao_aciona_selenium(selenium_falso: list[str]) -> None:
    verificador = criar_verificador(com_robots("User-agent: *\nDisallow: /\n"))
    assert coletar_portal(verificador.cliente, verificador, PORTAL["UFPI"]) == []
    assert selenium_falso == []


# ---------------------------------------------------------------- resiliência (CT-03)


@pytest.mark.parametrize("falha", ["http500", "timeout"])
def test_falha_em_um_portal_nao_interrompe_os_outros(
    falha: str, caplog: pytest.LogCaptureFixture
) -> None:
    def responder(requisicao: httpx.Request) -> httpx.Response:
        if requisicao.url.path == "/robots.txt":
            return httpx.Response(404)
        if requisicao.url.host == "uespi.br":
            if falha == "timeout":
                raise httpx.ReadTimeout("demorou", request=requisicao)
            return httpx.Response(500)
        sigla = "UFPI" if requisicao.url.host == "ufpi.br" else "IFPI"
        return httpx.Response(200, text=ler_fixture(PORTAL[sigla]))

    verificador = criar_verificador(responder)
    itens = coletar_todos(verificador.cliente, verificador)

    assert {item.instituicao for item in itens} == {"UFPI", "IFPI"}
    assert "UESPI: coleta falhou" in caplog.text


# ---------------------------------------------------------------- exportação (CT-05)


def amostra() -> list[PublicacaoIES]:
    return [
        publicacao(titulo='Inscrições abertas, "edição" nº 1', resumo="Ação; informação", data="09/12/2026"),
        publicacao(instituicao="IFPI", titulo="Qualificação"),
    ]


def test_exporta_json_utf8_indentado(tmp_path: Path) -> None:
    destino = tmp_path / "dados.json"
    exportar_json(amostra(), destino)
    texto = destino.read_text(encoding="utf-8")
    assert "Inscrições" in texto and "\\u00" not in texto
    assert '\n  {\n    "instituicao"' in texto
    assert [PublicacaoIES(**registro) for registro in json.loads(texto)] == amostra()


def test_exporta_csv_com_cabecalho_e_virgula(tmp_path: Path) -> None:
    destino = tmp_path / "dados.csv"
    exportar_csv(amostra(), destino)
    assert destino.read_bytes().startswith(codecs.BOM_UTF8 + b"instituicao,titulo,url,resumo,data\r\n")
    assert b"\r\r\n" not in destino.read_bytes()
    with destino.open(encoding="utf-8-sig", newline="") as arquivo:
        lidos = [PublicacaoIES(**linha) for linha in csv.DictReader(arquivo)]
    assert lidos == amostra()


def test_execucao_completa_gera_os_dois_arquivos(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    def responder(requisicao: httpx.Request) -> httpx.Response:
        if requisicao.url.path == "/robots.txt":
            return httpx.Response(404)
        sigla = {"ufpi.br": "UFPI", "uespi.br": "UESPI", "www.ifpi.edu.br": "IFPI"}
        return httpx.Response(200, text=ler_fixture(PORTAL[sigla[requisicao.url.host]]))

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(
        coletor, "criar_cliente", lambda: httpx.Client(transport=httpx.MockTransport(responder))
    )
    monkeypatch.setattr(coletor, "LimitadorDeTaxa", lambda: criar_limitador(RelogioFalso()))

    coletor.main([])

    registros = json.loads((tmp_path / "ies_piaui_dados.json").read_text(encoding="utf-8"))
    assert {registro["instituicao"] for registro in registros} == {"UFPI", "UESPI", "IFPI"}
    assert len((tmp_path / "ies_piaui_dados.csv").read_text(encoding="utf-8").splitlines()) == 7


def test_redirect_para_rota_bloqueada_nao_aciona_selenium(selenium_falso: list[str]) -> None:
    def responder(requisicao: httpx.Request) -> httpx.Response:
        if requisicao.url.path == "/robots.txt":
            return httpx.Response(200, text="User-agent: *" + chr(10) + "Disallow: /privado")
        if requisicao.url.path == "/privado":
            return httpx.Response(200, text="")
        return httpx.Response(302, headers={"Location": "https://ufpi.br/privado"})

    cliente = httpx.Client(transport=httpx.MockTransport(responder), follow_redirects=True)
    verificador = VerificadorRobots(cliente, criar_limitador(RelogioFalso()))

    assert coletar_todos(cliente, verificador, [PORTAL["UFPI"]]) == []
    assert selenium_falso == []
