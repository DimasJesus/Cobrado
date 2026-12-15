"""Cuenta las pruebas de la corrida para compararlas con el README (ver test_readme_pruebas.py).

Solo se considera "suite completa" si se recolectaron todos los archivos test_*.py de tests/ y no se
filtró nada (-k, -m, --deselect, --lf ni rutas con ::). Si no, la comparación se omite.
"""
from pathlib import Path

import pytest

CARPETA = Path(__file__).resolve().parent
CLAVE_TOTAL = pytest.StashKey[int]()
CLAVE_COMPLETA = pytest.StashKey[bool]()
_hubo_filtro = False


def pytest_deselected(items):
    global _hubo_filtro
    if items:
        _hubo_filtro = True


@pytest.hookimpl(trylast=True)
def pytest_collection_modifyitems(session, config, items):
    archivos = {Path(str(i.path)).resolve() for i in items}
    todos = {p.resolve() for p in CARPETA.rglob("test_*.py")}
    por_nodo = any("::" in str(a) for a in config.args)
    config.stash[CLAVE_TOTAL] = len(items)
    config.stash[CLAVE_COMPLETA] = archivos == todos and not por_nodo and not _hubo_filtro


def pytest_collection_finish(session):
    # -k / -m / --lf deseleccionan después de modifyitems: se revisa otra vez al final de la recolección.
    if _hubo_filtro:
        session.config.stash[CLAVE_COMPLETA] = False
    session.config.stash[CLAVE_TOTAL] = len(session.items)
