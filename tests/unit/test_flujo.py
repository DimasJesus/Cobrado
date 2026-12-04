"""Flujo completo con AWS simulado (moto) y pey/Shopify falsos:
Shopify orders/create -> página (cobro push / QR) -> webhook de pey -> orderMarkAsPaid."""
import base64
import hashlib
import hmac
import json
import time

import pytest

import clientes
import mantenimiento
import pagina
import pedidos
import pey_client
import pey_webhook
import shopify_client
import shopify_webhook
from tests.unit.conftest import FAKE_PEY_SECRET, FAKE_SHOPIFY_SECRET
from tests.unit.fakes import FakeOpener, http_error, shopify_responder
from tests.unit.test_pey_signature import headers_for

PEY_KEY = __import__("signature").decode_secret(FAKE_PEY_SECRET)

ORDEN = {
    "id": 5551234, "admin_graphql_api_id": "gid://shopify/Order/5551234", "order_number": 1001,
    "name": "#1001", "total_price": "0.01", "currency": "MXN", "financial_status": "pending",
    "payment_gateway_names": ["Pagar con CoDi"], "email": "ana.secreta@example.com",
    "customer": {"first_name": "Ana", "last_name": "Secreta"},
}


def evento_shopify(orden: dict, secreto: str = FAKE_SHOPIFY_SECRET, base64_body: bool = False) -> dict:
    cuerpo = json.dumps(orden).encode()
    firma = base64.b64encode(hmac.new(secreto.encode(), cuerpo, hashlib.sha256).digest()).decode()
    return {"body": base64.b64encode(cuerpo).decode() if base64_body else cuerpo.decode(),
            "isBase64Encoded": base64_body,
            "headers": {"X-Shopify-Hmac-Sha256": firma, "X-Shopify-Topic": "orders/create"}}


def evento_pey(payload: dict, key: bytes = PEY_KEY) -> dict:
    cuerpo = json.dumps(payload).encode()
    return {"body": cuerpo.decode(), "isBase64Encoded": False, "headers": headers_for(cuerpo, key=key)}


def api(metodo: str, recurso: str, numero: str | None = None, body: dict | None = None) -> dict:
    ev = {"httpMethod": metodo, "resource": recurso, "headers": {},
          "pathParameters": {"numero": numero} if numero is not None else None,
          "body": json.dumps(body) if body is not None else None}
    return pagina.handler(ev, None)


def aviso_pn(tx="01TXPN", monto=0.01, pedido="1001"):
    return {"type": "codi.pn.payment_received", "amount": monto, "transactionId": tx,
            "apiKeyId": "01KEY", "concept": "Pedido 1001", "datePaid": int(time.time()), "numRef": "1001",
            "metadata": {"clabe": "012180000000000000", "trackingKey": "RASTREO123",
                         "externalMetadata": {"pedido": pedido}}}


@pytest.fixture
def externos(aws, monkeypatch):
    """pey y Shopify falsos, conectados a los módulos de la Lambda."""
    estado = {"shopify_ok": True}
    pey_op = FakeOpener(lambda p: {"transactionId": "01TXPN", "codiId": "9" * 20}
                        if p["url"].endswith("/codi/pn")
                        else {"id": "IDCQR1", "qrString": "{}", "qrImage": "iVBORw0KGgo="})
    shop_op = FakeOpener(lambda p: shopify_responder(marcar_ok=estado["shopify_ok"])(p))
    monkeypatch.setattr(clientes, "pey", lambda: pey_client.PeyClient("pey_api_key_falsa", opener=pey_op))
    shop = shopify_client.ShopifyClient("tienda-prueba", "cid", "csec", opener=shop_op)
    monkeypatch.setattr(clientes, "shopify", lambda: shop)
    return {"tabla": aws, "pey": pey_op, "shopify": shop_op, "estado": estado}


def test_flujo_completo_push(externos, capsys):
    # 1) Shopify crea el pedido
    assert shopify_webhook.handler(evento_shopify(ORDEN), None)["statusCode"] == 200
    p = pedidos.obtener_pedido(externos["tabla"], "1001")
    assert p["estado"] == "pendiente"
    assert "ana.secreta" not in json.dumps(p, default=str) and "Ana" not in json.dumps(p, default=str)

    # 2) La página muestra el pedido (con "#" y espacios) sin datos personales
    r = api("GET", "/api/pedido/{numero}", " #1001 ")
    assert r["statusCode"] == 200
    assert json.loads(r["body"]) == {"pedido": "1001", "monto": "0.01", "moneda": "MXN",
                                     "estado": "pendiente", "intentos_restantes": 3}

    # 3) Cobro push: el monto del navegador se IGNORA
    r = api("POST", "/api/pedido/{numero}/push", "1001", {"telefono": "55 1234 5678", "monto": "0.00001"})
    assert r["statusCode"] == 200
    v = json.loads(r["body"])
    assert v["estado"] == "esperando" and v["cobro_tipo"] == "pn"
    enviado = externos["pey"].peticiones[0]["datos"]
    assert enviado["amount"] == 0.01 and enviado["phoneNumber"] == "5512345678"
    assert enviado["metadata"] == {"pedido": "1001", "origen": "cobraya"}

    # Mientras hay cobro activo no se permite otro
    assert api("POST", "/api/pedido/{numero}/qr", "1001")["statusCode"] == 409

    # 4) Llega el aviso de pey -> pagado -> orderMarkAsPaid
    r = pey_webhook.handler(evento_pey(aviso_pn()), None)
    assert r["statusCode"] == 200 and json.loads(r["body"])["resultado"] == "nuevo"
    assert pedidos.obtener_pedido(externos["tabla"], "1001")["estado"] == "pagado"
    mut = [x for x in externos["shopify"].peticiones if "graphql" in x["url"]][0]
    assert mut["datos"]["variables"] == {"input": {"id": "gid://shopify/Order/5551234"}}

    # 5) Reenvío del mismo aviso: no hace nada
    r = pey_webhook.handler(evento_pey(aviso_pn()), None)
    assert json.loads(r["body"])["resultado"] == "duplicado"
    assert len([x for x in externos["shopify"].peticiones if "graphql" in x["url"]]) == 1

    # La página ya dice pagado; los logs no traen datos bancarios ni teléfono
    assert json.loads(api("GET", "/api/pedido/{numero}", "1001")["body"])["estado"] == "pagado"
    logs = capsys.readouterr().out
    for sensible in ("012180000000000000", "RASTREO123", "5512345678", "ana.secreta", "pey_api_key_falsa"):
        assert sensible not in logs


def test_shopify_falla_y_mantenimiento_reintenta(externos):
    shopify_webhook.handler(evento_shopify(ORDEN), None)
    api("POST", "/api/pedido/{numero}/push", "1001", {"telefono": "5512345678"})
    externos["estado"]["shopify_ok"] = False
    pey_webhook.handler(evento_pey(aviso_pn()), None)
    p = pedidos.obtener_pedido(externos["tabla"], "1001")
    assert p["estado"] == "pagado_pendiente_shopify" and p["intentos_shopify"] == 1
    # El cliente ya ve "pagado"
    assert json.loads(api("GET", "/api/pedido/{numero}", "1001")["body"])["estado"] == "pagado"

    externos["estado"]["shopify_ok"] = True
    assert mantenimiento.handler({}, None)["shopify_ok"] == 1
    assert pedidos.obtener_pedido(externos["tabla"], "1001")["estado"] == "pagado"


def test_flujo_qr_y_pago_por_codi_qr_id(externos):
    shopify_webhook.handler(evento_shopify(ORDEN), None)
    r = api("POST", "/api/pedido/{numero}/qr", "1001")
    v = json.loads(r["body"])
    assert v["cobro_tipo"] == "qr" and v["qr_imagen"] == "iVBORw0KGgo="
    assert externos["pey"].peticiones[0]["datos"]["expiration"] == 600
    aviso = {"type": "codi.qr.payment_received", "amount": 0.01, "transactionId": "01TXQR",
             "codiQrId": "IDCQR1", "metadata": {"clabe": "0"}}  # sin externalMetadata: usa codiQrId
    r = pey_webhook.handler(evento_pey(aviso), None)
    assert json.loads(r["body"])["resultado"] == "nuevo"
    assert pedidos.obtener_pedido(externos["tabla"], "1001")["estado"] == "pagado"


def test_vencimiento_y_reintento(externos, monkeypatch):
    shopify_webhook.handler(evento_shopify(ORDEN), None)
    api("POST", "/api/pedido/{numero}/push", "1001", {"telefono": "5512345678"})
    real = pedidos.ahora()
    monkeypatch.setattr(pedidos, "ahora", lambda: real + 400)
    assert mantenimiento.handler({}, None)["vencidos"] == 1
    assert json.loads(api("GET", "/api/pedido/{numero}", "1001")["body"])["estado"] == "vencido"
    r = api("POST", "/api/pedido/{numero}/push", "1001", {"telefono": "5512345678"})
    assert r["statusCode"] == 200 and json.loads(r["body"])["intentos_restantes"] == 1


def test_error_de_pey_libera_el_cobro(externos, monkeypatch):
    shopify_webhook.handler(evento_shopify(ORDEN), None)
    op = FakeOpener(lambda p: http_error(p["url"], 400, {"error": {"type": "INVALID_PARAMETER"}}))
    monkeypatch.setattr(clientes, "pey", lambda: pey_client.PeyClient("k", opener=op))
    r = api("POST", "/api/pedido/{numero}/push", "1001", {"telefono": "5512345678"})
    assert r["statusCode"] == 502
    v = json.loads(api("GET", "/api/pedido/{numero}", "1001")["body"])
    assert v["estado"] == "pendiente" and "celular" in v["mensaje"]


def test_validaciones_de_la_pagina(externos):
    assert api("GET", "/api/pedido/{numero}", "abc")["statusCode"] == 400
    assert api("GET", "/api/pedido/{numero}", "999")["statusCode"] == 404
    shopify_webhook.handler(evento_shopify(ORDEN), None)
    assert api("POST", "/api/pedido/{numero}/push", "1001", {"telefono": "123"})["statusCode"] == 400
    assert externos["pey"].peticiones == []


def test_pagina_html_dice_quien_cobra_y_tiene_csp(aws):
    r = api("GET", "/pagar")
    assert r["statusCode"] == 200 and r["headers"]["Content-Type"].startswith("text/html")
    assert "Cobra: <strong>Tienda Prueba</strong>" in r["body"]
    assert "{{" not in r["body"]
    assert "nonce-" in r["headers"]["Content-Security-Policy"]


# ---- Webhook de Shopify ----

def test_shopify_hmac_invalido_401_y_no_guarda(aws):
    r = shopify_webhook.handler(evento_shopify(ORDEN, secreto="otro"), None)
    assert r["statusCode"] == 401
    assert pedidos.obtener_pedido(aws, "1001") is None


def test_shopify_body_base64_se_decodifica_antes_de_verificar(aws):
    assert shopify_webhook.handler(evento_shopify(ORDEN, base64_body=True), None)["statusCode"] == 200
    assert pedidos.obtener_pedido(aws, "1001")["estado"] == "pendiente"


def test_shopify_ignora_otros_metodos_de_pago_y_reintentos(aws):
    otra = {**ORDEN, "order_number": 2002, "payment_gateway_names": ["shopify_payments"]}
    assert shopify_webhook.handler(evento_shopify(otra), None)["statusCode"] == 200
    assert pedidos.obtener_pedido(aws, "2002") is None
    shopify_webhook.handler(evento_shopify(ORDEN), None)
    assert shopify_webhook.handler(evento_shopify(ORDEN), None)["statusCode"] == 200  # reintento


# ---- Webhook de pey ----

def test_pey_firma_invalida_401(externos):
    r = pey_webhook.handler(evento_pey(aviso_pn(), key=b"otro-secreto-que-no-es-el-de-pey"), None)
    assert r["statusCode"] == 401


def test_pey_monto_distinto_no_marca_shopify(externos):
    shopify_webhook.handler(evento_shopify({**ORDEN, "total_price": "100.00"}), None)
    r = pey_webhook.handler(evento_pey(aviso_pn(monto=1)), None)
    assert json.loads(r["body"])["resultado"] == "revisar"
    assert externos["shopify"].peticiones == []
    assert json.loads(api("GET", "/api/pedido/{numero}", "1001")["body"])["estado"] == "revisando"


def test_pey_evento_desconocido_200(externos):
    r = pey_webhook.handler(evento_pey({"type": "payment_link.status_updated"}), None)
    assert r["statusCode"] == 200
