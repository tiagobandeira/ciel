"""Testes de metadados das páginas HTML do server."""

from pathlib import Path
from xml.etree import ElementTree

from bs4 import BeautifulSoup

ROOT = Path(__file__).resolve().parents[2]
PAGINAS = (
    "web/templates/index.html",
    "web/static/ui/index.html",
)


def _soup(relativo: str) -> BeautifulSoup:
    return BeautifulSoup(
        (ROOT / relativo).read_text(encoding="utf-8"), "html.parser"
    )


def test_favicon_existe_e_e_um_svg_valido():
    favicon = ROOT / "web" / "static" / "favicon.svg"
    assert favicon.is_file(), "web/static/favicon.svg não encontrado"

    raiz = ElementTree.fromstring(favicon.read_text(encoding="utf-8"))
    assert raiz.tag.endswith("svg"), f"favicon não é SVG: tag {raiz.tag}"


def test_paginas_apontam_para_o_favicon():
    for relativo in PAGINAS:
        soup = _soup(relativo)
        links = soup.find_all("link")
        icon = next(
            (
                link for link in links
                if any("icon" in str(rel).lower() for rel in (link.get("rel") or []))
            ),
            None,
        )
        assert icon is not None, f"{relativo}: falta <link rel=\"icon\">"
        assert icon.get("href") == "/static/favicon.svg", (
            f"{relativo}: href do favicon deveria ser /static/favicon.svg"
        )


def test_paginas_tem_theme_color():
    esperado = {
        "web/templates/index.html": "#080d16",
        "web/static/ui/index.html": "#02050d",
    }
    for relativo, cor in esperado.items():
        soup = _soup(relativo)
        meta = soup.find("meta", attrs={"name": "theme-color"})
        assert meta is not None, f"{relativo}: falta <meta name=\"theme-color\">"
        assert (meta.get("content") or "").lower() == cor, (
            f"{relativo}: theme-color deveria ser {cor}"
        )
