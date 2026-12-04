"""Pruebas de pey_client y shopify_client con servidores HTTP falsos."""
import base64
import hashlib
import hmac
import json
from decimal import Decimal

import pytest

import pey_client
import shopify_client
from tests.unit.fakes import FakeOpener, http_error, shopify_responder

# ---------------- pey ----------------


def test_cobro_push_manda_campos_correctos():
    op = FakeOpener(lambda p: {"transactionId": "01TX", "codiId": "1" * 20})
    c = pey_client.PeyClient("key_falsa", opener=op)
    r = c.cobro_push(Decimal("0.01"), "5512345678", "Pedido 1001 Tienda Prueba con nombre largo largo",
                     {"pedido": "1001"}, num_ref="1001")
    assert r == {"transactionId": "01TX", "codiId": "1" * 20}
    p = op.peticiones[0]
    assert p["url"] == "https://api.pey.mx/codi/pn"
    assert p["headers"]["Authorization"] == "Bearer key_falsa"
    assert p["datos"]["amount"] == 0.01
    assert p["datos"]["phoneNumber"] == "5512345678"
    assert p["datos"]["expiration"] == 360
    assert p["datos"]["numRef"] == "1001"
    assert p["datos"]["metadata"] == {"pedido": "1001"}
    assert len(p["datos"]["concept"]) <= 40


@pytest.mark.parametrize("tel", ["551234567", "55123456789", "55-1234-567", ""])
def test_cobro_push_rechaza_telefono_invalido(tel):
    c = pey_client.PeyClient("k", opener=FakeOpener(lambda p: {}))
    with pytest.raises(ValueError):
        c.cobro_push(Decimal("1"), tel, "x", {})


def test_cobro_push_rechaza_monto_cero_y_vigencia_corta():
    c = pey_client.PeyClient("k", opener=FakeOpener(lambda p: {}))
    with pytest.raises(ValueError):
        c.cobro_push(Decimal("0"), "5512345678", "x", {})
    with pytest.raises(ValueError):
        c.cobro_push(Decimal("1"), "5512345678", "x", {}, expiracion=100)


def test_qr_siempre_con_vigencia_y_concepto_max_40():
    op = FakeOpener(lambda p: {"id": "IDC1", "qrString": "{}", "qrImage": "iVBOR"})
    c = pey_client.PeyClient("k", opener=op)
    r = c.crear_qr(Decimal("10.50"), "c" * 60, {"pedido": "7"}, expiracion=600)
    assert r["id"] == "IDC1"
    d = op.peticiones[0]["datos"]
    assert op.peticiones[0]["url"].endswith("/codi/qr")
    assert d["expiration"] == 600 and d["generateImage"] is True and len(d["concept"]) == 40
    with pytest.raises(ValueError):  # 0 = sin vencimiento: prohibido
        c.crear_qr(Decimal("1"), "x", {}, expiracion=0)


def test_error_de_pey_trae_tipo_y_request_id_sin_secretos():
    op = FakeOpener(lambda p: http_error(p["url"], 400, {"error": {
        "message": "phoneNumber must be a 10-digit string", "type": "INVALID_PARAMETER",
        "requestId": "req-1"}}))
    c = pey_client.PeyClient("key_super_secreta", opener=op)
    with pytest.raises(pey_client.PeyError) as e:
        c.cobro_push(Decimal("1"), "5512345678", "x", {})
    assert e.value.status == 400 and e.value.tipo == "INVALID_PARAMETER" and e.value.request_id == "req-1"
    assert "key_super_secreta" not in str(e.value)


def test_num_ref_ultimos_7_digitos():
    assert pey_client.num_ref_para("1001") == "1001"
    assert pey_client.num_ref_para("123456789") == "3456789"


def test_datos_minimos_no_incluyen_datos_bancarios():
    payload = {"type": "codi.qr.payment_received", "amount": 150, "transactionId": "01TX",
               "codiQrId": "abc", "datePaid": 1, "metadata": {
                   "clabe": "012180000000000000", "trackingKey": "x",
                   "externalMetadata": {"pedido": "1001"}}}
    d = pey_client.datos_minimos_pago(payload)
    assert d["monto"] == Decimal("150.00") and d["tipo"] == "qr" and d["codi_qr_id"] == "abc"
    assert "012180000000000000" not in repr(d)
    assert pey_client.pedido_en_metadata(payload) == "1001"
    assert pey_client.datos_minimos_pago({"type": "otro"}) is None


# ---------------- Shopify ----------------

SECRETO = "shpss_falso"


def firma_shopify(cuerpo: bytes, secreto: str = SECRETO) -> str:
    return base64.b64encode(hmac.new(secreto.encode(), cuerpo, hashlib.sha256).digest()).decode()


def test_hmac_shopify_valido_e_invalido():
    cuerpo = b'{"id":1,"order_number":1001}'
    assert shopify_client.verificar_webhook(SECRETO, cuerpo, firma_shopify(cuerpo))
    assert not shopify_client.verificar_webhook(SECRETO, cuerpo, firma_shopify(cuerpo, "otro"))
    assert not shopify_client.verificar_webhook(SECRETO, cuerpo + b" ", firma_shopify(cuerpo))
    assert not shopify_client.verificar_webhook(SECRETO, cuerpo, None)
    assert not shopify_client.verificar_webhook("", cuerpo, firma_shopify(cuerpo, ""))


def test_pedido_desde_webhook_solo_codi_y_sin_datos_personales():
    payload = {"id": 820982911946154508, "admin_graphql_api_id": "gid://shopify/Order/820982911946154508",
               "order_number": 1001, "name": "#1001", "total_price": "199.90", "currency": "MXN",
               "financial_status": "pending", "payment_gateway_names": ["Pagar  con CoDi"],
               "email": "cliente@example.com", "customer": {"first_name": "Ana"},
               "token": "b1946ac92492d2347c6235b4d2611184",
               "order_status_url": "https://jsmith.myshopify.com/548380009/orders/b1946ac92492d2347c6235b4d2611184/authenticate"}
    p = shopify_client.pedido_desde_webhook(payload, "pagar con codi")
    assert p == {"numero": "1001", "monto": Decimal("199.90"), "moneda": "MXN",
                 "shopify_gid": "gid://shopify/Order/820982911946154508", "estado_financiero": "pending",
                 "clave_hash": hashlib.sha256(b"b1946ac92492d2347c6235b4d2611184").hexdigest()}
    assert "b1946ac92492d2347c6235b4d2611184" not in json.dumps(p, default=str)
    payload["payment_gateway_names"] = ["shopify_payments"]
    assert shopify_client.pedido_desde_webhook(payload, "Pagar con CoDi") is None


@pytest.mark.parametrize("entrada", ["tienda-prueba", "tienda-prueba.myshopify.com",
                                     "https://Tienda-Prueba.myshopify.com/admin"])
def test_normalizar_dominio(entrada):
    assert shopify_client.normalizar_dominio(entrada) == "tienda-prueba.myshopify.com"


def test_dominio_ajeno_rechazado():
    with pytest.raises(shopify_client.ShopifyError):
        shopify_client.normalizar_dominio("evil.com")


def test_token_client_credentials_se_cachea():
    reloj = {"t": 1000.0}
    op = FakeOpener(shopify_responder())
    c = shopify_client.ShopifyClient("tienda-prueba", "cid", "csecret", opener=op, clock=lambda: reloj["t"])
    c.marcar_pagado("gid://shopify/Order/1")
    c.marcar_pagado("gid://shopify/Order/2")
    tokens = [p for p in op.peticiones if p["url"].endswith("/access_token")]
    assert len(tokens) == 1
    assert tokens[0]["datos"] == {"grant_type": "client_credentials", "client_id": "cid",
                                  "client_secret": "csecret"}
    gql = [p for p in op.peticiones if "graphql.json" in p["url"]]
    assert gql[0]["url"] == "https://tienda-prueba.myshopify.com/admin/api/2026-10/graphql.json"
    assert gql[0]["headers"]["X-shopify-access-token"] == "tok_falso"
    assert gql[0]["datos"]["variables"] == {"input": {"id": "gid://shopify/Order/1"}}
    reloj["t"] += 86399 - 30  # a menos de 60 s de vencer: pide otro
    c.marcar_pagado("gid://shopify/Order/3")
    assert len([p for p in op.peticiones if p["url"].endswith("/access_token")]) == 2


def test_marcar_pagado_ya_pagado_es_exito_idempotente():
    c = shopify_client.ShopifyClient("t", "i", "s", opener=FakeOpener(shopify_responder(ya_pagado=True)))
    assert c.marcar_pagado("gid://shopify/Order/1") == "PAID"


def test_marcar_pagado_falla_si_no_quedo_pagado():
    def responder(p):
        if "estadoPedido" in p["datos"].get("query", ""):
            return {"data": {"order": {"displayFinancialStatus": "VOIDED"}}}
        return shopify_responder(ya_pagado=True)(p)
    c = shopify_client.ShopifyClient("t", "i", "s", opener=FakeOpener(responder))
    with pytest.raises(shopify_client.ShopifyError):
        c.marcar_pagado("gid://shopify/Order/1")


def test_crear_webhook_orders_create():
    op = FakeOpener(shopify_responder())
    c = shopify_client.ShopifyClient("t", "i", "s", opener=op)
    sub = c.crear_webhook("ORDERS_CREATE", "https://x.example/prod/webhook/shopify")
    assert sub["topic"] == "ORDERS_CREATE"
    assert op.peticiones[-1]["datos"]["variables"]["webhookSubscription"] == {
        "uri": "https://x.example/prod/webhook/shopify"}
