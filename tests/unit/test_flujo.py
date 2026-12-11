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
CLAVE = "4f9baf2b8ebd0f75ec73eb9bac6e4519"  # "token" del pedido de Shopify (32 hex)

ORDEN = {
    "id": 5551234, "admin_graphql_api_id": "gid://shopify/Order/5551234", "order_number": 1001,
    "name": "#1001", "total_price": "0.01", "currency": "MXN", "financial_status": "pending",
    "payment_gateway_names": ["Pagar con CoDi"], "email": "ana.secreta@example.com",
    "customer": {"first_name": "Ana", "last_name": "Secreta"},
    "token": CLAVE,
    # Como en la tienda real: order_status_url llega SIN "key".
    "order_status_url": f"https://tienda-prueba.myshopify.com/56174706753/orders/{CLAVE}/authenticate",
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


def api(metodo: str, recurso: str, numero: str | None = None, body: dict | None = None,
        k: str | None = CLAVE) -> dict:
    ev = {"httpMethod": metodo, "resource": recurso, "headers": {},
          "pathParameters": {"numero": numero} if numero is not None else None,
          "queryStringParameters": {"k": k} if k is not None else None,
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
    # El cliente ya ve "pagado", pero aún no confirmado en la tienda
    v = json.loads(api("GET", "/api/pedido/{numero}", "1001")["body"])
    assert v["estado"] == "pagado" and v["en_tienda"] is False

    externos["estado"]["shopify_ok"] = True
    assert mantenimiento.handler({}, None)["shopify_ok"] == 1
    assert pedidos.obtener_pedido(externos["tabla"], "1001")["estado"] == "pagado"
    assert json.loads(api("GET", "/api/pedido/{numero}", "1001")["body"])["en_tienda"] is True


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
    # Regla 7.3: siempre visible quién cobra (encabezado y junto a cada monto)
    assert '<header class="encabezado">\n    <strong>Tienda Prueba</strong>' in r["body"]
    assert r["body"].count("Te cobra <strong>Tienda Prueba</strong>") == 4  # esperando, otro número, QR, vencido
    assert "{{" not in r["body"]
    csp = r["headers"]["Content-Security-Policy"]
    assert "nonce-" in csp
    # Solo se abre lo necesario para la tipografía Figtree
    assert "style-src 'nonce-" in csp and "https://fonts.googleapis.com;" in csp
    assert "font-src https://fonts.gstatic.com;" in csp
    assert "default-src 'none'" in csp and "connect-src 'self'" in csp and "img-src data:;" in csp
    assert r["headers"]["Referrer-Policy"] == "no-referrer"  # Google no ve la URL con k
    # Sin formulario de número de pedido: el enlace con pedido y k viene en el correo.
    assert "Abre el botón de pago que te llegó en tu correo de confirmación." in r["body"]
    assert 'id="pedido"' not in r["body"]
    assert 'params.get("k")' in r["body"] and '"?k=" + encodeURIComponent(clave)' in r["body"]


# ---- Clave del pedido (parámetro k = "token" del pedido de Shopify) ----

RUTAS = [("GET", "/api/pedido/{numero}", None),
         ("POST", "/api/pedido/{numero}/push", {"telefono": "5512345678"}),
         ("POST", "/api/pedido/{numero}/qr", None)]


def test_clave_correcta_permite_ver_y_cobrar(externos):
    shopify_webhook.handler(evento_shopify(ORDEN), None)
    r = api("GET", "/api/pedido/{numero}", "1001", k=CLAVE)
    assert r["statusCode"] == 200 and json.loads(r["body"])["pedido"] == "1001"
    assert api("POST", "/api/pedido/{numero}/qr", "1001", k=CLAVE)["statusCode"] == 200
    assert len(externos["pey"].peticiones) == 1


@pytest.mark.parametrize("metodo,recurso,body", RUTAS)
@pytest.mark.parametrize("k", ["clave-incorrecta", CLAVE[:-1], CLAVE.upper(), CLAVE + "0"])
def test_clave_incorrecta_404_igual_que_inexistente(externos, metodo, recurso, body, k):
    shopify_webhook.handler(evento_shopify(ORDEN), None)
    inexistente = api(metodo, recurso, "999", body, k=k)
    r = api(metodo, recurso, "1001", body, k=k)
    assert r["statusCode"] == 404 and inexistente["statusCode"] == 404
    assert r["body"] == inexistente["body"]
    assert externos["pey"].peticiones == []
    assert pedidos.obtener_pedido(externos["tabla"], "1001")["cobros"] == 0


@pytest.mark.parametrize("metodo,recurso,body", RUTAS)
@pytest.mark.parametrize("k", [None, ""])
def test_sin_clave_404_igual_que_inexistente(externos, metodo, recurso, body, k):
    shopify_webhook.handler(evento_shopify(ORDEN), None)
    r = api(metodo, recurso, "1001", body, k=k)
    assert r["statusCode"] == 404
    assert r["body"] == api(metodo, recurso, "999", body, k=CLAVE)["body"]
    assert externos["pey"].peticiones == []


def test_clave_se_revisa_antes_que_el_telefono(externos):
    shopify_webhook.handler(evento_shopify(ORDEN), None)
    # Teléfono inválido + clave incorrecta: 404 (no 400), para no revelar que el pedido existe.
    assert api("POST", "/api/pedido/{numero}/push", "1001", {"telefono": "1"}, k="x")["statusCode"] == 404


def test_clave_nunca_se_guarda_ni_se_loguea_en_claro(externos, capsys):
    shopify_webhook.handler(evento_shopify(ORDEN), None)
    api("GET", "/api/pedido/{numero}", "1001", k=CLAVE)
    api("POST", "/api/pedido/{numero}/push", "1001", {"telefono": "5512345678"}, k=CLAVE)
    api("GET", "/api/pedido/{numero}", "1001", k="otra-clave")
    p = pedidos.obtener_pedido(externos["tabla"], "1001")
    assert p["clave_hash"] == hashlib.sha256(CLAVE.encode()).hexdigest()
    todo = json.dumps(externos["tabla"].scan()["Items"], default=str)
    assert CLAVE not in todo
    salida = capsys.readouterr().out
    assert CLAVE not in salida and "otra-clave" not in salida


# ---- Webhook de Shopify ----

def test_shopify_hmac_invalido_401_y_no_guarda(aws):
    r = shopify_webhook.handler(evento_shopify(ORDEN, secreto="otro"), None)
    assert r["statusCode"] == 401
    assert pedidos.obtener_pedido(aws, "1001") is None


def test_shopify_body_base64_se_decodifica_antes_de_verificar(aws):
    assert shopify_webhook.handler(evento_shopify(ORDEN, base64_body=True), None)["statusCode"] == 200
    assert pedidos.obtener_pedido(aws, "1001")["estado"] == "pendiente"


_SIN_TOKEN = object()


@pytest.mark.parametrize("token", [_SIN_TOKEN, None, "", "   ", 12345, ["x"]])
def test_shopify_webhook_sin_token_se_ignora(aws, capsys, token):
    orden = {k: v for k, v in ORDEN.items() if k != "token"}
    # Aunque order_status_url trajera "key", ya no se usa: la clave es solo el token.
    orden["order_status_url"] += "?key=abcdefg"
    if token is not _SIN_TOKEN:
        orden["token"] = token
    r = shopify_webhook.handler(evento_shopify(orden), None)
    assert r["statusCode"] == 200 and json.loads(r["body"])["ok"]
    assert pedidos.obtener_pedido(aws, "1001") is None
    salida = capsys.readouterr().out
    assert "sin token" in salida
    assert "ana.secreta" not in salida and "Secreta" not in salida and "abcdefg" not in salida


def test_shopify_webhook_sin_key_en_order_status_url_se_acepta(aws, capsys):
    # Caso de la tienda real: order_status_url sin "key", pero con token.
    assert "key=" not in ORDEN["order_status_url"]
    assert shopify_webhook.handler(evento_shopify(ORDEN), None)["statusCode"] == 200
    p = pedidos.obtener_pedido(aws, "1001")
    assert p["clave_hash"] == hashlib.sha256(CLAVE.encode()).hexdigest()
    assert CLAVE not in capsys.readouterr().out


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


# ---- /push acepta los mismos formatos que el cobro automático (normalizar_telefono) ----

@pytest.mark.parametrize("escrito", ["+52 442 123 4567", "+5214421234567", "442-123-4567"])
def test_push_normaliza_el_telefono(externos, capsys, escrito):
    shopify_webhook.handler(evento_shopify(ORDEN), None)
    r = api("POST", "/api/pedido/{numero}/push", "1001", {"telefono": escrito})
    assert r["statusCode"] == 200 and json.loads(r["body"])["estado"] == "esperando"
    assert externos["pey"].peticiones[0]["datos"]["phoneNumber"] == "4421234567"
    # Nunca se guarda ni se loguea (ni en parte)
    todo = json.dumps(externos["tabla"].scan()["Items"], default=str)
    salida = capsys.readouterr().out
    for trozo in {"4421234567"[i:i + 6] for i in range(5)} | {escrito}:
        assert trozo not in todo and trozo not in salida


@pytest.mark.parametrize("escrito", ["+52 442 123 456", "+1 442 123 4567", "4421234", "abc", ""])
def test_push_telefono_invalido_sigue_dando_400(externos, capsys, escrito):
    shopify_webhook.handler(evento_shopify(ORDEN), None)
    r = api("POST", "/api/pedido/{numero}/push", "1001", {"telefono": escrito})
    assert r["statusCode"] == 400 and json.loads(r["body"]) == {"error": "Escribe tu celular a 10 dígitos."}
    assert externos["pey"].peticiones == []
    assert pedidos.obtener_pedido(externos["tabla"], "1001")["cobros"] == 0
    assert "442123" not in capsys.readouterr().out


def test_pagina_html_campo_de_celular(aws):
    cuerpo = api("GET", "/pagar")["body"]
    # Prefijo fijo dentro de la misma caja, fuera del input (no se puede editar)
    assert '<span class="prefijo" aria-hidden="true">+52</span>' in cuerpo
    assert cuerpo.index('class="telcaja"') < cuerpo.index('class="prefijo"') < cuerpo.index('id="tel"')
    assert '<label for="tel" class="tel-etiqueta">Tu número de celular</label>' in cuerpo
    assert 'placeholder="442 123 4567"' in cuerpo
    assert 'var ERROR_TEL = "Escribe tu número de celular de 10 dígitos.";' in cuerpo
    assert 'id="tel" type="tel" inputmode="tel"' in cuerpo
    assert "maxlength" not in cuerpo  # se recorta en JS: así se puede pegar "+52 1 442 123 4567"
    # Letra grande (>= 16 px evita el zoom automático de iOS) y casilla a todo lo ancho
    assert "font-size:clamp(20px, 6.2vw, 24px)" in cuerpo and "min-height:60px" in cuerpo and "width:100%" in cuerpo
    assert '<p class="ayuda" id="telAyuda">10 dígitos, como lo das en cualquier lugar.</p>' in cuerpo
    # Se envía el número normalizado (10 dígitos), no lo que se ve en pantalla
    assert 'var tel = normalizarTelefono($("tel").value);' in cuerpo
    assert 'cobrar("/push", { telefono: tel });' in cuerpo


# ---- Funciones JS del campo de celular, ejecutadas con node (se omiten si no hay node) ----

def _js_telefono(casos: list) -> list:
    import re
    import shutil
    import subprocess
    node = shutil.which("node")
    if not node:
        pytest.skip("node no está instalado")
    html = pagina._PLANTILLA
    codigo = re.search(r"// <telefono>[^\n]*\n(.*?)// </telefono>", html, re.S).group(1)
    script = codigo + """
const casos = JSON.parse(require("fs").readFileSync(0, "utf8"));
const salida = casos.map(c => c[0] === "norm" ? normalizarTelefono(c[1])
  : c[0] === "fmt" ? formatearTelefono(c[1]) : ajustarTelefono(c[1], c[2], c[3], c[4]));
process.stdout.write(JSON.stringify(salida));
"""
    r = subprocess.run([node, "-e", script], input=json.dumps(casos), capture_output=True,
                       text=True, encoding="utf-8", timeout=30)
    assert r.returncode == 0, r.stderr
    return json.loads(r.stdout)


ENTRADAS_TEL = ["+52 442 123 4567", "+5214421234567", "442-123-4567", "442 123 4567", "4421234567",
                "521 442 123 4567", "52 442 123 4567", "(442) 123-4567", "+52 442 123 456",
                "+1 442 123 4567", "4421234", "abc", "", "535598765432", "5225598765432"]


def test_js_normaliza_igual_que_el_backend():
    js = _js_telefono([["norm", e] for e in ENTRADAS_TEL])
    assert js == [pey_client.normalizar_telefono(e) for e in ENTRADAS_TEL]


def test_js_formatea_mientras_escriben():
    entradas = ["", "4", "44", "442", "4421", "442123", "4421234", "4421234567"]
    assert _js_telefono([["fmt", e] for e in entradas]) == [
        "", "4", "44", "442", "442 1", "442 123", "442 123 4", "442 123 4567"]


@pytest.mark.parametrize("valor,cursor,tipo,anteriores,esperado", [
    # Escribir al final: se agregan espacios y el cursor queda al final
    ("4421", 4, "insertText", "442", {"valor": "442 1", "cursor": 5, "digitos": "4421"}),
    ("442 1234", 8, "insertText", "442123", {"valor": "442 123 4", "cursor": 9, "digitos": "4421234"}),
    # Máximo 10 dígitos visibles
    ("442 123 45678", 13, "insertText", "4421234567",
     {"valor": "442 123 4567", "cursor": 12, "digitos": "4421234567"}),
    # Escribir en medio: el cursor se queda después del dígito escrito, no salta al final
    ("4492 123 4567", 3, "insertText", "4421234567",
     {"valor": "449 212 3456", "cursor": 3, "digitos": "4492123456"}),
    ("442 1293 456", 7, "insertText", "442123456",
     {"valor": "442 129 3456", "cursor": 7, "digitos": "4421293456"}),
    # Borrar un dígito en medio
    ("442 13 4567", 5, "deleteContentBackward", "4421234567",
     {"valor": "442 134 567", "cursor": 5, "digitos": "442134567"}),
    # Borrar justo después de un espacio ("442 |123 4567"): el navegador quita el espacio;
    # se borra el dígito de antes para que no se quede atorado
    ("442123 4567", 3, "deleteContentBackward", "4421234567",
     {"valor": "441 234 567", "cursor": 2, "digitos": "441234567"}),
    ("442 1234567", 7, "deleteContentBackward", "4421234567",
     {"valor": "442 124 567", "cursor": 6, "digitos": "442124567"}),
    # Suprimir sobre un espacio ("442| 123 4567"): se borra el dígito siguiente
    ("442123 4567", 3, "deleteContentForward", "4421234567",
     {"valor": "442 234 567", "cursor": 3, "digitos": "442234567"}),
    ("442 1234567", 7, "deleteContentForward", "4421234567",
     {"valor": "442 123 567", "cursor": 7, "digitos": "442123567"}),
    # Pegar con lada de país
    ("+52 442 123 4567", 16, "insertFromPaste", "", {"valor": "442 123 4567", "cursor": 12, "digitos": "4421234567"}),
    ("5214421234567", 13, "insertFromPaste", "", {"valor": "442 123 4567", "cursor": 12, "digitos": "4421234567"}),
    ("+52 1 442 123 4567", 18, "insertFromPaste", "", {"valor": "442 123 4567", "cursor": 12, "digitos": "4421234567"}),
    ("442-123-4567", 12, "insertFromPaste", "", {"valor": "442 123 4567", "cursor": 12, "digitos": "4421234567"}),
    # Letras: se ignoran
    ("44a2", 4, "insertText", "44", {"valor": "442", "cursor": 3, "digitos": "442"}),
])
def test_js_ajusta_valor_y_cursor(valor, cursor, tipo, anteriores, esperado):
    assert _js_telefono([["ajustar", valor, cursor, tipo, anteriores]]) == [esperado]


def test_js_de_la_pagina_compila(aws):
    import re
    import shutil
    import subprocess
    node = shutil.which("node")
    if not node:
        pytest.skip("node no está instalado")
    cuerpo = api("GET", "/pagar")["body"]
    js = re.search(r"<script nonce=\"[^\"]+\">(.*?)</script>", cuerpo, re.S).group(1)
    r = subprocess.run([node, "-e", "new Function(require('fs').readFileSync(0, 'utf8'))"],
                       input=js, capture_output=True, text=True, encoding="utf-8", timeout=30)
    assert r.returncode == 0, r.stderr


# ---- Rediseño "cobrado": textos, identidad y accesibilidad ----

TEXTOS_PANTALLAS = [
    # 1. Esperando (push)
    "<h1>Revisa tu celular</h1>",
    "Te enviamos una solicitud de cobro a la app de tu banco. Ábrela y acéptala.",
    "<li>Abre la notificación de tu banco</li>",
    "<li><span>Revisa que el monto sea <strong class=\"jsMonto\"></strong></span></li>",
    "<li>Acéptala y listo</li>",
    "Esperando tu pago… <span class=\"jsRestante\"></span>",
    "Podrás enviarlo a otro número en&nbsp;</span>",
    "Por seguridad solo puede haber una solicitud activa a la vez.",
    # 2. Otro número
    "<h1>¿A qué número te lo enviamos?</h1>",
    "Usa el celular que tienes registrado en la app de tu banco.",
    ">Enviar solicitud de cobro</button>",
    "Total del pedido",
    "¿Estás en computadora? Paga con código QR",
    # 3. QR
    "<h1>Escanea con la app de tu banco</h1>",
    "Busca la opción CoDi o “Pagar con QR”.",
    "Prefiero que me llegue al celular",
    # 4. Pagado
    "<h1>¡Pago recibido!</h1>",
    'id="pagadoTienda">Tu pedido ya aparece como pagado en la tienda.</p>',
    'id="pagadoPendiente" hidden>Recibimos tu pago; la tienda lo confirmará en unos minutos.</p>',
    "<dt>Pedido</dt>", "<dt>Pagaste</dt>",
    "Ya puedes cerrar esta página.",
    # 5. Vencido
    "<h1>La solicitud venció</h1>",
    "No te preocupes: no se te cobró nada. Puedes pedir una nueva en un toque.",
    ">Enviar nueva solicitud</button>",
    ">Usar otro número</button>",
    '"Te quedan " + n + " intentos para este pedido."',
    # Errores sin culpar al usuario
    "<h1>No pudimos abrir tu pedido</h1>",
    "Algo falló de nuestro lado. Intenta de nuevo en un momento.",
    "No pudimos conectarnos. Revisa tu internet e intenta de nuevo.",
    # Pie
    "<span>Cobro seguro con CoDi® de Banco de México · procesado por pey</span>",
    '<span class="marca">con tecnología de <span class="logo">',
    "<strong>Cobrado</strong></span></span>",
]


@pytest.mark.parametrize("texto", TEXTOS_PANTALLAS)
def test_pagina_textos_del_rediseno(aws, texto):
    assert texto in api("GET", "/pagar")["body"]


def test_pagina_identidad_cobrado(aws):
    cuerpo = api("GET", "/pagar")["body"]
    # Tipografía y tokens de color
    assert "family=Figtree:wght@400;500;600;700" in cuerpo
    for token in ("--azul:#1F3FBF", "--azul-hover:#16308F", "--azul-suave:#EAF0FF", "--tinta:#0E1B2C",
                  "--texto:#3D4756", "--apagado:#5A6472", "--papel:#FAFAF7", "--borde:#E6E4DD",
                  "--borde-suave:#EEEDE8", "--verde:#137A4B", "--verde-suave:#E9F5EE",
                  "--aviso:#8A5A00", "--aviso-suave:#FFF3D6", "--error:#B42318"):
        assert token in cuerpo
    # Logo: cuadro azul radio 18/64 con palomita blanca
    assert 'rx="6.75" fill="#1F3FBF"' in cuerpo and 6.75 / 24 == 18 / 64
    assert 'd="M5 12.5l4.5 4.5L19 7.5" fill="none" stroke="#fff" stroke-width="2.6" stroke-linecap="round"' in cuerpo
    # Botones 56 px, radio 14, una línea; foco visible; movimiento reducido; montos tabulares
    assert "height:56px" in cuerpo and "border-radius:14px" in cuerpo and "white-space:nowrap" in cuerpo
    assert ":focus-visible { outline:3px solid var(--azul)" in cuerpo
    assert "@media (prefers-reduced-motion: reduce)" in cuerpo
    assert ".monto { font-size:34px" in cuerpo and "tabular-nums" in cuerpo
    assert ".pagina { max-width:420px" in cuerpo
    # El verde solo en "pagado"
    assert cuerpo.count("var(--verde)") == 1 and cuerpo.count("var(--verde-suave)") == 1
    assert cuerpo.count('class="icono verde"') == 1 and cuerpo.count('class="caja verde"') == 1
    assert cuerpo.index('class="icono verde"') > cuerpo.index('<section id="pagado"')


def test_pagina_sin_emojis(aws):
    cuerpo = api("GET", "/pagar")["body"]
    raros = {c for c in cuerpo if ord(c) > 0x2100}  # acentos, “”, …, ® y · están por debajo
    assert raros == set()


def test_pagina_estados_existentes_y_vistas(aws):
    cuerpo = api("GET", "/pagar")["body"]
    # Solo los estados que da vista_publica
    for estado in ('"pagado"', '"revisando"', '"pendiente"', '"esperando"', '"vencido"'):
        assert "v.estado === " + estado in cuerpo
    for vista in ("vCargando", "buscar", "vEsperando", "cobrar", "vQr", "pagado", "vVencido", "revisando"):
        assert f'<section id="{vista}"' in cuerpo
    # Barra de progreso con la vigencia que ya conoce el código (push 390 s, QR 600 s)
    assert 'v.cobro_tipo === "qr" ? 600 : 390' in cuerpo
    # Sin estilos en línea (los bloquea la CSP): la barra se mueve con transform desde JS
    assert ' style="' not in cuerpo
    # El celular solo vive en memoria de la página
    assert "localStorage" not in cuerpo and "sessionStorage" not in cuerpo and "document.cookie" not in cuerpo


def test_otro_numero_espera_a_que_venza_la_solicitud_activa(aws):
    cuerpo = api("GET", "/pagar")["body"]
    # Ya no hay enlace que lleve a un 409: botón secundario deshabilitado con la cuenta regresiva
    assert "¿No te llegó?" not in cuerpo and 'id="lnkOtro"' not in cuerpo
    assert ('<button id="btnOtro" class="boton secundario" type="button" disabled>'
            '<span id="otroTexto">Podrás enviarlo a otro número en&nbsp;</span>'
            '<span class="jsRestante" id="otroRestante"></span></button>') in cuerpo
    assert cuerpo.index('id="btnOtro"') > cuerpo.index('<section id="vEsperando"')
    assert cuerpo.index('id="btnOtro"') < cuerpo.index('<section id="cobrar"')
    assert '<p class="nota centrada">Por seguridad solo puede haber una solicitud activa a la vez.</p>' in cuerpo
    # Misma cuenta regresiva; al llegar a 0 se habilita y lleva a escribir el número
    assert ('{ boton: "btnOtro", texto: "otroTexto", cuenta: "otroRestante",\n'
            '      espera: "Podrás enviarlo a otro número en", listo: "Enviar a otro número" }') in cuerpo
    assert "var listo = restante <= 0;" in cuerpo and "$(c.boton).disabled = !listo;" in cuerpo
    assert "$(c.texto).textContent = listo ? c.listo : c.espera" in cuerpo and "$(c.cuenta).hidden = listo;" in cuerpo
    assert '["btnOtro", "btnCelular"].forEach(function (id) {' in cuerpo
    assert '$(id).addEventListener("click", function () { if (restante <= 0) irANumero(); });' in cuerpo
    # Si el estado pasa a vencido, la pantalla de vencido ofrece "Usar otro número"
    assert 'else if (v.estado === "vencido") { mostrar("vVencido"); }' in cuerpo
    # Una sola línea: botones con white-space:nowrap y letra que se ajusta en pantallas chicas
    assert ".boton { display:flex;" in cuerpo and "white-space:nowrap" in cuerpo
    assert ".boton.secundario { background:#fff; color:var(--azul); border:1.5px solid var(--azul);" in cuerpo
    assert "font-size:clamp(14px, 4.4vw, 17px)" in cuerpo
    # Deshabilitado pero legible (sin opacidad), sin innerHTML
    assert ".boton.secundario:disabled { opacity:1; background:#fff; color:var(--apagado);" in cuerpo
    assert "innerHTML" not in cuerpo


def test_qr_al_celular_espera_a_que_venza_el_qr(aws):
    cuerpo = api("GET", "/pagar")["body"]
    # Igual que en "Revisa tu celular": nada de enlaces que lleven a un 409 mientras el QR está activo
    assert 'id="lnkCelular"' not in cuerpo
    assert ('<button id="btnCelular" class="boton secundario" type="button" disabled>'
            '<span id="celularTexto">Podrás pedirlo a tu celular en&nbsp;</span>'
            '<span class="jsRestante" id="celularRestante"></span></button>') in cuerpo
    qr, siguiente = cuerpo.index('<section id="vQr"'), cuerpo.index('<section id="pagado"')
    assert qr < cuerpo.index('id="btnCelular"') < siguiente
    nota = '<p class="nota centrada">Por seguridad solo puede haber una solicitud activa a la vez.</p>'
    assert qr < cuerpo.index(nota, qr) < siguiente and cuerpo.count(nota) == 2
    # Al llegar a 0 recupera el texto original y lleva a escribir el número
    assert ('{ boton: "btnCelular", texto: "celularTexto", cuenta: "celularRestante",\n'
            '      espera: "Podrás pedirlo a tu celular en", listo: "Prefiero que me llegue al celular" }') in cuerpo


def test_pie_marca_como_nombre_de_producto(aws):
    cuerpo = api("GET", "/pagar")["body"]
    pie = cuerpo[cuerpo.index('<footer class="pie">'):cuerpo.index("</footer>")]
    # "con tecnología de" + logo + "Cobrado" (con C mayúscula), ya no "· cobrado" como si fuera un estado
    assert "<strong>cobrado</strong>" not in cuerpo and "procesado por pey ·" not in pie
    marca = pie[pie.index('<span class="marca">'):]
    assert marca.index("con tecnología de") < marca.index("<svg") < marca.index("<strong>Cobrado</strong>")
    assert 'rx="6.75" fill="#1F3FBF"' in marca and 'd="M5 12.5l4.5 4.5L19 7.5"' in marca
    # Centrada, en su propia línea y sin partirse; el texto hereda color apagado y tamaño del pie
    assert (".marca { flex-basis:100%; display:inline-flex; align-items:center; justify-content:center; "
            "gap:6px; white-space:nowrap; }") in cuerpo
    assert ".pie { display:flex;" in cuerpo and "color:var(--apagado); font-size:13px;" in cuerpo
    assert cuerpo.count('<footer class="pie">') == 1  # el mismo pie para todas las pantallas


def test_paso_2_revisa_el_monto_no_el_nombre(aws):
    # La notificación del banco solo dice "CoDi": no pedimos buscar el nombre de la tienda en ella
    cuerpo = api("GET", "/pagar")["body"]
    assert "Revisa que diga" not in cuerpo
    pasos = cuerpo[cuerpo.index('<ol class="pasos">'):cuerpo.index("</ol>")]
    assert pasos.count("<li>") == 3
    assert "Revisa que el monto sea <strong class=\"jsMonto\"></strong>" in pasos
    assert "Tienda Prueba" not in pasos


def test_vencido_muestra_las_tres_opciones_de_pago(aws):
    cuerpo = api("GET", "/pagar")["body"]
    ven = cuerpo[cuerpo.index('<section id="vVencido"'):cuerpo.index('<section id="revisando"')]
    # En orden: nueva solicitud (principal), QR (secundario con ícono), otro número (enlace)
    nueva = ven.index('<button id="btnNueva" class="boton accion" type="button">Enviar nueva solicitud</button>')
    qr = ven.index('<button id="btnQrVencido" class="boton secundario accion" type="button"><svg class="ico"')
    otro = ven.index('<button id="lnkOtroVencido" class="enlace" type="button">Usar otro número</button>')
    assert nueva < qr < otro
    boton_qr = ven[qr:ven.index("</button>", qr)]
    assert boton_qr.endswith("</svg>Pagar con código QR")  # ícono a la izquierda del texto
    assert 'aria-hidden="true"' in boton_qr and "<rect" in boton_qr
    # Genera el QR directo, igual que el botón QR de la pantalla de número
    assert '["btnQr", "btnQrVencido"].forEach(function (id) {' in cuerpo
    assert '$(id).addEventListener("click", function () { pedirNumero = false; cobrar("/qr"); });' in cuerpo
    # Ícono de trazo, botones de 56 px en una línea, separación entre botones
    assert ".boton svg.ico { flex:none; width:20px; height:20px;" in cuerpo and "fill:none; stroke:currentColor;" in cuerpo
    assert "height:56px" in cuerpo and "white-space:nowrap" in cuerpo and ".boton + .boton { margin-top:12px; }" in cuerpo


def test_ninguna_pantalla_esconde_una_forma_de_pago(aws):
    """Cada botón que lleva a pagar dice cómo: celular/número o QR."""
    cuerpo = api("GET", "/pagar")["body"]
    textos = {
        "btnPush": "Enviar solicitud de cobro",                  # pantalla de número (al celular)
        "btnQr": "¿Estás en computadora? Paga con código QR",
        "btnOtro": "otro número",                                # "Revisa tu celular"
        "btnCelular": "celular",                                 # QR -> celular
        "btnNueva": "Enviar nueva solicitud",                    # vencido
        "btnQrVencido": "Pagar con código QR",
        "lnkOtroVencido": "Usar otro número",
    }
    for id_, texto in textos.items():
        i = cuerpo.index(f'<button id="{id_}"')
        assert texto in cuerpo[i:cuerpo.index("</button>", i)], id_
    # El QR se puede pedir desde las dos pantallas donde se puede iniciar un cobro sin otro activo
    assert cuerpo.count('cobrar("/qr")') == 1 and 'id="btnQrVencido"' in cuerpo and 'id="btnQr"' in cuerpo

