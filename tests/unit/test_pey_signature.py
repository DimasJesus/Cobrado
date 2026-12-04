"""Pruebas de la verificación de firma Standard Webhooks (con un secreto FALSO)."""
import base64
import hashlib
import hmac
import time

import pytest

import signature

FAKE_SECRET = "whsec_" + base64.b64encode(b"secreto-falso-solo-para-pruebas!").decode()
KEY = signature.decode_secret(FAKE_SECRET)
BODY = b'{"amount":0.01,"type":"codi.pn.payment_received","transactionId":"01TX"}'


def sign(msg_id: str, ts: int, body: bytes, key: bytes = KEY) -> str:
    content = f"{msg_id}.{ts}.".encode() + body
    return "v1," + base64.b64encode(hmac.new(key, content, hashlib.sha256).digest()).decode()


def headers_for(body: bytes, ts: int | None = None, key: bytes = KEY) -> dict:
    ts = int(time.time()) if ts is None else ts
    return {
        "webhook-id": "msg_prueba",
        "webhook-timestamp": str(ts),
        "webhook-signature": sign("msg_prueba", ts, body, key),
    }


def test_firma_valida():
    signature.verify(KEY, headers_for(BODY), BODY)


def test_vector_de_ejemplo_del_estandar():
    # Ejemplo público de la especificación Standard Webhooks (no es un secreto real).
    key = signature.decode_secret("whsec_MfKQ9r8GKYqrTwjUPD8ILPZIo2LaLaSw")
    headers = {
        "webhook-id": "msg_p5jXN8AQM9LWM0D4loKWxJek",
        "webhook-timestamp": "1614265330",
        "webhook-signature": "v1,g0hM9SsE+OTPJTGt/tmIKtSyZlE3uFJELVlNIOLJ1OE=",
    }
    signature.verify(key, headers, b'{"test": 2432232314}', now=1614265330)


def test_firma_invalida_con_otro_secreto():
    otro = b"otro-secreto-que-no-es-el-de-pey"
    with pytest.raises(signature.InvalidSignature):
        signature.verify(KEY, headers_for(BODY, key=otro), BODY)


def test_cuerpo_alterado_es_invalido():
    with pytest.raises(signature.InvalidSignature):
        signature.verify(KEY, headers_for(BODY), BODY.replace(b"0.01", b"999"))


def test_timestamp_viejo_es_rechazado():
    viejo = int(time.time()) - 301
    with pytest.raises(signature.InvalidSignature):
        signature.verify(KEY, headers_for(BODY, ts=viejo), BODY)


def test_faltan_encabezados():
    with pytest.raises(signature.InvalidSignature):
        signature.verify(KEY, {}, BODY)


def test_encabezados_sin_importar_mayusculas_y_varias_firmas():
    h = headers_for(BODY)
    mixed = {
        "Webhook-Id": h["webhook-id"],
        "WEBHOOK-TIMESTAMP": h["webhook-timestamp"],
        "Webhook-Signature": "v1,firmaInvalida= " + h["webhook-signature"],
    }
    signature.verify(KEY, mixed, BODY)
