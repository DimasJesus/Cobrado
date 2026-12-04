"""Verificación de firmas Standard Webhooks (https://www.standardwebhooks.com/).

pey firma cada aviso (codi.pn/codi.qr.payment_received) con los encabezados webhook-id, webhook-timestamp y
webhook-signature. Solo usa la librería estándar: no hay dependencias nuevas.
"""
import base64
import hashlib
import hmac
import time

TOLERANCE_SECONDS = 300  # 5 minutos: evita que reenvíen un aviso viejo


class InvalidSignature(Exception):
    """El aviso no viene de pey (o fue alterado). El mensaje nunca incluye secretos."""


def decode_secret(secret: str) -> bytes:
    """Convierte 'whsec_<base64>' en los bytes de la llave HMAC."""
    if secret.startswith("whsec_"):
        secret = secret[len("whsec_"):]
    return base64.b64decode(secret)


def verify(key: bytes, headers: dict, body: bytes, now: int | None = None) -> None:
    """Lanza InvalidSignature si la firma no es válida; si es válida no regresa nada."""
    h = {k.lower(): v for k, v in (headers or {}).items()}
    msg_id = h.get("webhook-id")
    timestamp = h.get("webhook-timestamp")
    signature_header = h.get("webhook-signature")
    if not msg_id or not timestamp or not signature_header:
        raise InvalidSignature("faltan encabezados de firma")

    try:
        ts = int(timestamp)
    except ValueError:
        raise InvalidSignature("webhook-timestamp no es un número") from None
    if now is None:
        now = int(time.time())
    if abs(now - ts) > TOLERANCE_SECONDS:
        raise InvalidSignature("webhook-timestamp fuera de la tolerancia de 300 s")

    # Contenido firmado: "{id}.{timestamp}." + cuerpo crudo (sin re-serializar el JSON).
    signed_content = f"{msg_id}.{timestamp}.".encode("utf-8") + body
    expected = base64.b64encode(hmac.new(key, signed_content, hashlib.sha256).digest())

    # El encabezado puede traer varias firmas separadas por espacio: "v1,<firma> v1,<otra>".
    for part in signature_header.split(" "):
        version, _, sig = part.partition(",")
        if version == "v1" and hmac.compare_digest(expected, sig.encode("utf-8")):
            return
    raise InvalidSignature("ninguna firma coincide")
