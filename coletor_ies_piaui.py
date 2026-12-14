"""Monitor acadêmico das instituições públicas de ensino superior do Piauí."""

from __future__ import annotations

import argparse
import csv
import json
import logging
import ssl
import time
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from pathlib import Path
from typing import Literal
from urllib.parse import urljoin, urlsplit
from urllib.robotparser import RobotFileParser

import httpx
import truststore
from bs4 import BeautifulSoup
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    HttpUrl,
    ValidationError,
    field_validator,
)
from selenium import webdriver
from selenium.webdriver.common.by import By
from selenium.webdriver.remote.webdriver import WebDriver
from selenium.webdriver.support import expected_conditions as EC
from selenium.webdriver.support.ui import WebDriverWait

USER_AGENT = "MonitorAcademicoIESPiaui/1.0 (atividade academica)"
TIMEOUT = 15.0
INTERVALO_MINIMO = 2.0
LIMITE_POR_PORTAL = 10
ARQUIVO_JSON = Path("ies_piaui_dados.json")
ARQUIVO_CSV = Path("ies_piaui_dados.csv")

logger = logging.getLogger("coletor_ies_piaui")


# ---------------------------------------------------------------- portais


@dataclass(frozen=True)
class Portal:
    """Endereço e seletores CSS de um portal, levantados no DevTools."""

    sigla: Literal["UFPI", "UESPI", "IFPI"]
    url: str
    bloco: str
    link: str
    data: str
    resumo: str | None = None


PORTAIS: tuple[Portal, ...] = (
    Portal(
        sigla="UFPI",
        url="https://ufpi.br/ultimas-noticias-ufpi",
        bloco="div.blog-item",
        link='h2[itemprop="name"] a',
        data=".item-content .info",
    ),
    Portal(
        sigla="UESPI",
        url="https://uespi.br/uespi/",
        bloco="article.eael-grid-post",
        link="h2.eael-entry-title a",
        data=".eael-posted-on time",
        resumo=".eael-grid-post-excerpt p",
    ),
    Portal(
        sigla="IFPI",
        url="https://www.ifpi.edu.br/noticias",
        bloco="#content-core div.tileItem",
        link="h2.tileHeadline a",
        data=".documentByLine .summary-view-icon",
    ),
)


# ---------------------------------------------------------------- modelo


class PublicacaoIES(BaseModel):
    """Uma publicação coletada de um dos portais."""

    model_config = ConfigDict(str_strip_whitespace=True)

    instituicao: Literal["UFPI", "UESPI", "IFPI"]
    titulo: str = Field(min_length=1)
    url: HttpUrl
    resumo: str | None = None
    data: str | None = None

    @field_validator("titulo", "resumo", "data", mode="before")
    @classmethod
    def normalizar_espacos(cls, valor: object) -> object:
        """Remove espaços e quebras de linha sobrando, inclusive no meio."""
        if isinstance(valor, str):
            return " ".join(valor.split())
        return valor

    @field_validator("resumo", "data")
    @classmethod
    def vazio_vira_nulo(cls, valor: str | None) -> str | None:
        return valor or None


# ---------------------------------------------------------------- rate limiting


class LimitadorDeTaxa:
    """Garante um intervalo mínimo entre requisições ao mesmo domínio."""

    def __init__(
        self,
        intervalo: float = INTERVALO_MINIMO,
        relogio: Callable[[], float] = time.monotonic,
        dormir: Callable[[float], None] = time.sleep,
    ) -> None:
        self.intervalo = intervalo
        self._relogio = relogio
        self._dormir = dormir
        self._ultimo_acesso: dict[str, float] = {}

    def aguardar(self, url: str, atraso_pedido: float = 0.0) -> None:
        """Chamar antes de toda requisição. Usa o maior dos dois intervalos."""
        dominio = urlsplit(url).netloc
        anterior = self._ultimo_acesso.get(dominio)
        if anterior is not None:
            espera = max(self.intervalo, atraso_pedido) - (self._relogio() - anterior)
            if espera > 0:
                self._dormir(espera)
        self._ultimo_acesso[dominio] = self._relogio()


# ---------------------------------------------------------------- robots.txt


def unir_blocos_curinga(texto: str) -> list[str]:
    """Junta blocos repetidos de ``User-agent: *``.

    O RobotFileParser só considera o primeiro deles, e o portal da UESPI tem dois.
    """
    grupos: list[tuple[list[str], list[str]]] = []
    for linha in texto.splitlines():
        chave, separador, valor = linha.split("#", 1)[0].partition(":")
        if not separador:
            continue
        chave, valor = chave.strip().lower(), valor.strip()
        if chave == "user-agent":
            if not grupos or grupos[-1][1]:
                grupos.append(([], []))
            grupos[-1][0].append(valor)
        elif chave in ("allow", "disallow", "crawl-delay", "request-rate") and grupos:
            grupos[-1][1].append(f"{chave}: {valor}")

    saida: list[str] = []
    regras_curinga: list[str] = []
    for agentes, regras in grupos:
        especificos = [a for a in agentes if a != "*"]
        if especificos:
            saida += [f"User-agent: {a}" for a in especificos] + regras + [""]
        if "*" in agentes:
            # "Disallow:" vazio não bloqueia nada e, unido a outros, os anularia.
            regras_curinga += [r for r in regras if r != "disallow: "]
    if regras_curinga:
        saida += ["User-agent: *", *regras_curinga]
    return saida


class VerificadorRobots:
    """Consulta o robots.txt (uma vez por domínio) antes de cada coleta."""

    def __init__(
        self,
        cliente: httpx.Client,
        limitador: LimitadorDeTaxa,
        user_agent: str = USER_AGENT,
    ) -> None:
        self.cliente = cliente
        self.limitador = limitador
        self.user_agent = user_agent
        self._cache: dict[str, RobotFileParser] = {}
        self._registradas: set[str] = set()

    def _carregar(self, url: str) -> RobotFileParser:
        partes = urlsplit(url)
        endereco = f"{partes.scheme}://{partes.netloc}/robots.txt"
        if endereco in self._cache:
            return self._cache[endereco]

        parser = RobotFileParser(endereco)
        self.limitador.aguardar(endereco)
        try:
            # RobotFileParser.read() não aceita timeout, por isso a busca é feita aqui.
            resposta = self.cliente.get(
                endereco, headers={"User-Agent": self.user_agent}, timeout=TIMEOUT
            )
        except httpx.HTTPError as erro:
            logger.error("robots.txt inacessível em %s: %r", endereco, erro)
            parser.disallow_all = True
        else:
            status = resposta.status_code
            logger.info("robots.txt %s respondeu %s", endereco, status)
            if status == 200:
                parser.parse(unir_blocos_curinga(resposta.text.lstrip("﻿")))
            elif status in (401, 403, 429) or status >= 500:
                parser.disallow_all = True
            else:
                parser.allow_all = True

        self._cache[endereco] = parser
        return parser

    def permitido(self, url: str) -> bool:
        liberado = self._carregar(url).can_fetch(self.user_agent, url)
        if url not in self._registradas:
            self._registradas.add(url)
            logger.log(
                logging.INFO if liberado else logging.WARNING,
                "robots.txt: %s %s para o User-Agent %r",
                url,
                "permitido" if liberado else "BLOQUEADO",
                self.user_agent,
            )
        return liberado

    def aguardar_vez(self, url: str) -> None:
        """Aplica o rate limiting, respeitando o Crawl-delay se houver."""
        atraso = self._carregar(url).crawl_delay(self.user_agent)
        self.limitador.aguardar(url, float(atraso or 0))


# ---------------------------------------------------------------- coleta estática


class RotaBloqueada(Exception):
    """A página redirecionou para um endereço proibido pelo robots.txt."""


def criar_cliente() -> httpx.Client:
    """Cliente HTTP que valida certificados pelo sistema operacional.

    O servidor ufpi.br envia o certificado intermediário errado. O Windows busca o
    certo sozinho; o OpenSSL usado pelo Python, não. A verificação continua ligada.
    """
    return httpx.Client(
        timeout=TIMEOUT,
        follow_redirects=True,
        headers={"User-Agent": USER_AGENT},
        verify=truststore.SSLContext(ssl.PROTOCOL_TLS_CLIENT),
    )


def extrair_publicacoes(
    html: str, portal: Portal, url_base: str, limite: int = LIMITE_POR_PORTAL
) -> list[PublicacaoIES]:
    """Faz o parsing do HTML, sem acessar a rede."""
    publicacoes: list[PublicacaoIES] = []
    vistas: set[str] = set()

    for bloco in BeautifulSoup(html, "html.parser").select(portal.bloco):
        link = bloco.select_one(portal.link)
        href = str(link.get("href", "")).strip() if link else ""
        if not link or not href:
            logger.warning("%s: bloco sem link, ignorado", portal.sigla)
            continue

        url = urljoin(url_base, href)
        if url in vistas:
            continue

        data = bloco.select_one(portal.data)
        resumo = bloco.select_one(portal.resumo) if portal.resumo else None
        try:
            publicacao = PublicacaoIES(
                instituicao=portal.sigla,
                titulo=link.get_text(),
                url=url,
                data=data.get_text() if data else None,
                resumo=resumo.get_text() if resumo else None,
            )
        except ValidationError as erro:
            logger.warning("%s: registro inválido descartado (%s): %s", portal.sigla, url, erro)
            continue

        vistas.add(url)
        publicacoes.append(publicacao)
        if len(publicacoes) == limite:
            break

    return publicacoes


def coletar_estatico(
    cliente: httpx.Client, verificador: VerificadorRobots, portal: Portal
) -> list[PublicacaoIES]:
    """Baixa a página com HTTPX, se o robots.txt permitir.

    Erros de rede e respostas 4xx/5xx são propagados para quem chamou.
    """
    if not verificador.permitido(portal.url):
        return []

    verificador.aguardar_vez(portal.url)
    resposta = cliente.get(portal.url)
    resposta.raise_for_status()

    url_final = str(resposta.url)
    if url_final != portal.url and not verificador.permitido(url_final):
        # Exceção, e não lista vazia, para que o Selenium não tente a mesma rota.
        raise RotaBloqueada(url_final)

    publicacoes = extrair_publicacoes(resposta.text, portal, url_final)
    logger.info("%s: %d registros no HTML estático", portal.sigla, len(publicacoes))
    return publicacoes


# ---------------------------------------------------------------- fallback dinâmico


def criar_driver() -> WebDriver:
    opcoes = webdriver.ChromeOptions()
    opcoes.add_argument("--headless=new")
    opcoes.add_argument(f"--user-agent={USER_AGENT}")
    # Não espera imagens e afins: quem decide quando a página serve é o WebDriverWait.
    opcoes.page_load_strategy = "eager"
    return webdriver.Chrome(options=opcoes)


def coletar_com_selenium(
    verificador: VerificadorRobots,
    portal: Portal,
    fabrica_driver: Callable[[], WebDriver] = criar_driver,
) -> list[PublicacaoIES]:
    """Abre a página no Chrome headless, para conteúdo montado por JavaScript."""
    if not verificador.permitido(portal.url):
        return []

    driver = fabrica_driver()
    try:
        driver.set_page_load_timeout(TIMEOUT)
        verificador.aguardar_vez(portal.url)
        driver.get(portal.url)
        WebDriverWait(driver, TIMEOUT).until(
            EC.presence_of_all_elements_located(
                (By.CSS_SELECTOR, f"{portal.bloco} {portal.link}")
            )
        )
        url_final = driver.current_url
        if url_final != portal.url and not verificador.permitido(url_final):
            return []
        publicacoes = extrair_publicacoes(driver.page_source, portal, url_final)
        logger.info("%s: %d registros via Selenium", portal.sigla, len(publicacoes))
        return publicacoes
    finally:
        driver.quit()


# ---------------------------------------------------------------- persistência


def exportar_json(publicacoes: Iterable[PublicacaoIES], destino: Path = ARQUIVO_JSON) -> None:
    registros = [publicacao.model_dump(mode="json") for publicacao in publicacoes]
    with destino.open("w", encoding="utf-8") as arquivo:
        json.dump(registros, arquivo, ensure_ascii=False, indent=2)


def exportar_csv(publicacoes: Iterable[PublicacaoIES], destino: Path = ARQUIVO_CSV) -> None:
    # utf-8-sig é UTF-8 com BOM, para o Excel reconhecer os acentos.
    # newline="" evita linhas em branco extras no Windows.
    with destino.open("w", encoding="utf-8-sig", newline="") as arquivo:
        escritor = csv.DictWriter(arquivo, fieldnames=list(PublicacaoIES.model_fields))
        escritor.writeheader()
        escritor.writerows(publicacao.model_dump(mode="json") for publicacao in publicacoes)


# ---------------------------------------------------------------- orquestração


def coletar_portal(
    cliente: httpx.Client,
    verificador: VerificadorRobots,
    portal: Portal,
    forcar_selenium: bool = False,
) -> list[PublicacaoIES]:
    """Tenta o HTML estático e recorre ao Selenium se não vier nenhum registro."""
    if not verificador.permitido(portal.url):
        return []

    if not forcar_selenium:
        publicacoes = coletar_estatico(cliente, verificador, portal)
        if publicacoes:
            return publicacoes
        logger.warning("%s: nada no HTML estático, acionando Selenium", portal.sigla)

    return coletar_com_selenium(verificador, portal)


def coletar_todos(
    cliente: httpx.Client,
    verificador: VerificadorRobots,
    portais: Iterable[Portal] = PORTAIS,
    forcar_selenium: bool = False,
) -> list[PublicacaoIES]:
    """Coleta todos os portais; a falha de um não interrompe os outros."""
    publicacoes: list[PublicacaoIES] = []
    for portal in portais:
        try:
            publicacoes += coletar_portal(cliente, verificador, portal, forcar_selenium)
        except Exception as erro:  # isolamento proposital: qualquer erro fica no portal
            logger.error("%s: coleta falhou: %s: %s", portal.sigla, type(erro).__name__, erro)
    return publicacoes


def main(argumentos: list[str] | None = None) -> None:
    analisador = argparse.ArgumentParser(description="Monitor acadêmico das IES do Piauí")
    analisador.add_argument(
        "--forcar-selenium",
        action="store_true",
        help="pula o HTML estático, para demonstrar o fallback",
    )
    opcoes = analisador.parse_args(argumentos)

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)

    with criar_cliente() as cliente:
        verificador = VerificadorRobots(cliente, LimitadorDeTaxa())
        publicacoes = coletar_todos(cliente, verificador, forcar_selenium=opcoes.forcar_selenium)
    exportar_json(publicacoes)
    exportar_csv(publicacoes)
    logger.info(
        "Total: %d registros salvos em %s e %s", len(publicacoes), ARQUIVO_JSON, ARQUIVO_CSV
    )


if __name__ == "__main__":
    main()
