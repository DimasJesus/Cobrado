"""Utilidades pequeñas para eventos de API Gateway (integración proxy de Lambda)."""
import base64
import json


def cuerpo_crudo(event: dict) -> bytes:
    """Regresa el cuerpo EXACTO que llegó (necesario para verificar firmas HMAC)."""
    raw = event.get("body") or ""
    if event.get("isBase64Encoded"):
        return base64.b64decode(raw)
    return raw.encode("utf-8")


def encabezados(event: dict) -> dict:
    """Encabezados en minúsculas (API Gateway puede cambiar mayúsculas)."""
    return {k.lower(): v for k, v in (event.get("headers") or {}).items()}


def json_resp(status: int, data: dict, headers: dict | None = None) -> dict:
    h = {"Content-Type": "application/json; charset=utf-8", "Cache-Control": "no-store"}
    if headers:
        h.update(headers)
    return {"statusCode": status, "headers": h, "body": json.dumps(data, ensure_ascii=False)}


def log(**campos) -> None:
    """Log en una línea JSON. Nunca pases aquí teléfonos, datos bancarios ni secretos."""
    print(json.dumps(campos, ensure_ascii=False, default=str))
