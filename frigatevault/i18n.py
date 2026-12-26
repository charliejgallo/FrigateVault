"""Idiomas del panel, los avisos y los sensores.

El texto de origen es el español del código y hace de clave, como en gettext:
`tr("Hace {0} que no contesta", x)`. Cada idioma es un fichero en `web/i18n/` que
comparten el servidor y el panel; para añadir otro basta con traducir uno. Si a
un idioma le falta una frase sale en español, nunca un hueco ni un error.

Hay un idioma por instalación y no uno por navegador: los avisos y los sensores
de Home Assistant son para toda la casa, y con dos ajustes acabarían diciendo
cosas distintas del mismo problema.
"""

from __future__ import annotations

import json
import logging
import os

log = logging.getLogger(__name__)

DIR = os.path.join(os.path.dirname(__file__), "web", "i18n")
SOURCE = "es"

_lang = SOURCE
_texts: dict[str, str] = {}


def _load(code: str) -> dict:
    with open(os.path.join(DIR, code + ".json"), encoding="utf-8") as f:
        return json.load(f)


def available() -> dict[str, str]:
    """Código → nombre del idioma, en ese mismo idioma."""
    out = {SOURCE: "Español"}
    for f in sorted(os.listdir(DIR)):
        if f.endswith(".json"):
            out[f[:-5]] = _load(f[:-5])["name"]
    return out


def set_language(code: str) -> str:
    """Cambia el idioma. Uno desconocido no impide arrancar: queda el español."""
    global _lang, _texts
    code = (code or SOURCE).strip().lower()
    if code != SOURCE and code not in available():
        log.warning("idioma desconocido: %r; se usa %s", code, SOURCE)
        code = SOURCE
    _texts = {} if code == SOURCE else _load(code)["texts"]
    _lang = code
    return code


def language() -> str:
    return _lang


def texts() -> dict[str, str]:
    return _texts


def N_(text: str) -> str:
    """Marca un texto que se traducirá más tarde, al mostrarlo."""
    return text


def tr(text: str, *args) -> str:
    out = _texts.get(text, text)
    return out.format(*args) if args else out
