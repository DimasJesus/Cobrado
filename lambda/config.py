"""Lectura de parámetros de SSM Parameter Store (SecureString) con caché de 5 minutos.

Los valores viven solo en AWS (los creas a mano, ver README). Aquí se piden por
nombre corto, p. ej. obtener("pey-api-key") lee "/cobraya/pey-api-key".
"""
import os
import time

TTL_SEGUNDOS = 300  # se vuelve a leer como máximo cada 5 min (toma rotaciones sin redeploy)
_clock = time.monotonic  # reloj reemplazable en pruebas
_cache: dict[str, tuple[str, float]] = {}
_ssm = None


class ConfigError(Exception):
    """Falta un parámetro en SSM. El mensaje solo lleva nombres, nunca valores."""


def _cliente_ssm():
    global _ssm
    if _ssm is None:
        import boto3
        _ssm = boto3.client("ssm")
    return _ssm


def _prefijo() -> str:
    return os.environ.get("SSM_PREFIX", "/cobraya").rstrip("/")


def obtener(*nombres: str) -> dict[str, str]:
    """Regresa {nombre_corto: valor}. Lanza ConfigError si alguno no existe."""
    ahora = _clock()
    faltan = [n for n in nombres if n not in _cache or ahora - _cache[n][1] >= TTL_SEGUNDOS]
    if faltan:
        completos = {f"{_prefijo()}/{n}": n for n in faltan}
        resp = _cliente_ssm().get_parameters(Names=list(completos), WithDecryption=True)
        if resp.get("InvalidParameters"):
            raise ConfigError("faltan parámetros en SSM: " + ", ".join(sorted(resp["InvalidParameters"])))
        for p in resp["Parameters"]:
            _cache[completos[p["Name"]]] = (p["Value"].strip(), ahora)
    return {n: _cache[n][0] for n in nombres}


def limpiar_cache() -> None:
    global _ssm
    _cache.clear()
    _ssm = None
