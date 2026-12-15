"""El README dice cuántas pruebas hay; esta prueba falla si ese número no es el real.

Solo compara cuando corre la suite completa (`pytest -q`); con -k, -m o un solo archivo se omite.
"""
import re
from pathlib import Path

import pytest

from tests.conftest import CLAVE_COMPLETA, CLAVE_TOTAL

README = Path(__file__).resolve().parents[2] / "README.md"


def test_readme_dice_el_numero_real_de_pruebas(request):
    numeros = re.findall(r"\*\*(\d+) pruebas\*\*", README.read_text(encoding="utf-8"))
    assert len(numeros) == 1, "El número de pruebas debe aparecer una sola vez en el README como **N pruebas**"
    if not request.config.stash.get(CLAVE_COMPLETA, False):
        pytest.skip("Solo se compara al correr la suite completa")
    real = request.config.stash[CLAVE_TOTAL]
    assert int(numeros[0]) == real, f"El README dice {numeros[0]} pruebas, pero hay {real}: actualiza el README"
