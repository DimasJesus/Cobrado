"""Lambda de la página de pago y su pequeña API (todo en español).

GET  /  y  /pagar                    -> página HTML (móvil primero, sin frameworks)
GET  /api/pedido/{numero}?k=...      -> estado del pedido (la página lo consulta cada 3 s)
POST /api/pedido/{numero}/push?k=... -> {"telefono": "5512345678"}: cobro CoDi al celular
POST /api/pedido/{numero}/qr?k=...   -> QR CoDi con vigencia (para pagar desde computadora)

"k" es el parámetro "key" de order_status_url de Shopify (llega en el botón del correo de
confirmación). Sin k, o con k incorrecta, la respuesta es la misma 404 que para un pedido
inexistente: saber el número de pedido no basta. k nunca se loguea.

El monto SIEMPRE sale del pedido guardado (total de Shopify); se ignora cualquier monto
que mande el navegador. Solo se muestran número de pedido, monto, estado y QR.
"""
import html
import json
import os
import re
import secrets
from pathlib import Path

import clientes
import config
import pedidos
import pey_client
from http_utils import cuerpo_crudo, json_resp, log

VIGENCIA_PUSH = pey_client.EXPIRACION_MINIMA        # 360 s: lo que dura el cobro en el banco
MARGEN_VENCIMIENTO = 30                              # lo marcamos vencido un poco después
VIGENCIA_QR = int(os.environ.get("VIGENCIA_QR", "600"))  # NUNCA 0 (sería pagable varias veces)
_PLANTILLA = (Path(__file__).parent / "pagina.html").read_text(encoding="utf-8")


def _max_cobros() -> int:
    return int(os.environ.get("MAX_COBROS_POR_PEDIDO", "5"))


def _comercio() -> str:
    return os.environ.get("COMERCIO_NOMBRE", "la tienda")


def _concepto(numero: str) -> str:
    return f"Pedido {numero} {_comercio()}"[:pey_client.LARGO_MAX_CONCEPTO]


def _pagina(event) -> dict:
    nonce = secrets.token_urlsafe(16)
    cuerpo = (_PLANTILLA.replace("{{NONCE}}", nonce)
              .replace("{{COMERCIO}}", html.escape(_comercio()))
              .replace("{{MAX_COBROS}}", str(_max_cobros())))
    csp = (f"default-src 'none'; script-src 'nonce-{nonce}'; style-src 'nonce-{nonce}'; "
           "img-src data:; connect-src 'self'; form-action 'none'; base-uri 'none'; "
           "frame-ancestors 'none'")
    return {"statusCode": 200, "body": cuerpo, "headers": {
        "Content-Type": "text/html; charset=utf-8", "Cache-Control": "no-store",
        "Content-Security-Policy": csp, "X-Content-Type-Options": "nosniff",
        "Referrer-Policy": "no-referrer"}}


def _numero(event) -> str | None:
    crudo = ((event.get("pathParameters") or {}).get("numero") or "")
    from urllib.parse import unquote
    return pedidos.normalizar_pedido(unquote(crudo))


def _cuerpo_json(event) -> dict:
    try:
        d = json.loads(cuerpo_crudo(event) or b"{}")
        return d if isinstance(d, dict) else {}
    except (json.JSONDecodeError, UnicodeDecodeError):
        return {}


NO_ENCONTRADO = "No encontramos ese pedido. Revisa el número."


def _no_encontrado() -> dict:
    return json_resp(404, {"error": NO_ENCONTRADO})


def _clave(event) -> str | None:
    """Parámetro de consulta "k". No se loguea nunca."""
    return (event.get("queryStringParameters") or {}).get("k") or None


def _pedido_autorizado(numero: str, clave: str | None) -> dict | None:
    """El pedido si existe Y la clave coincide; si no, None (sin distinguir el motivo)."""
    p = pedidos.obtener_pedido(pedidos.tabla(), numero)
    return p if pedidos.clave_valida(p, clave) else None


def _estado(p: dict) -> dict:
    return json_resp(200, pedidos.vista_publica(p, pedidos.ahora(), _max_cobros()))


def _cobrar(numero: str, tipo: str, telefono: str | None) -> dict:
    t = pedidos.tabla()
    ahora = pedidos.ahora()
    vigencia = VIGENCIA_PUSH + MARGEN_VENCIMIENTO if tipo == "pn" else VIGENCIA_QR
    try:
        p = pedidos.reservar_cobro(t, numero, tipo, ahora, vigencia, _max_cobros())
    except pedidos.CobroNoPermitido as e:
        if e.codigo == "no_existe":
            return _no_encontrado()
        cuerpo = {"error": str(e), "codigo": e.codigo}
        actual = pedidos.obtener_pedido(t, numero)
        if actual:
            cuerpo["pedido"] = pedidos.vista_publica(actual, ahora, _max_cobros())
        return json_resp(409, cuerpo)

    metadata = {"pedido": numero, "origen": "cobraya"}
    try:
        api = clientes.pey()
        if tipo == "pn":
            r = api.cobro_push(p["monto"], telefono, _concepto(numero), metadata,
                               num_ref=pey_client.num_ref_para(numero), expiracion=VIGENCIA_PUSH)
            pedidos.registrar_referencia(t, numero, p["cobro_id"], "pn", r["transactionId"], ahora)
        else:
            r = api.crear_qr(p["monto"], _concepto(numero), metadata,
                             num_ref=pey_client.num_ref_para(numero), expiracion=VIGENCIA_QR)
            pedidos.registrar_referencia(t, numero, p["cobro_id"], "qr", r["id"], ahora,
                                         qr_texto=r.get("qrString"), qr_imagen=r.get("qrImage"))
    except (pey_client.PeyError, config.ConfigError, ValueError) as e:
        # Sin teléfono ni API key en el log: solo el tipo de error de pey.
        log(msg="cobro rechazado", pedido=numero, tipo=tipo,
            status=getattr(e, "status", None), error_tipo=getattr(e, "tipo", None),
            request_id=getattr(e, "request_id", None))
        mensaje = "No pudimos generar el cobro. Intenta de nuevo en un momento."
        if getattr(e, "tipo", None) == "INVALID_PARAMETER" and tipo == "pn":
            mensaje = "Revisa tu número de celular (debe estar registrado en CoDi en tu app bancaria)."
        pedidos.liberar_cobro(t, numero, p["cobro_id"], mensaje, ahora)
        return json_resp(502, {"error": mensaje})

    log(msg="cobro enviado", pedido=numero, tipo=tipo)
    actual = pedidos.obtener_pedido(t, numero)
    return json_resp(200, pedidos.vista_publica(actual, pedidos.ahora(), _max_cobros()))


def handler(event, context):
    metodo = event.get("httpMethod", "GET")
    recurso = event.get("resource", "/")

    if metodo == "GET" and recurso in ("/", "/pagar"):
        return _pagina(event)

    if not recurso.startswith("/api/pedido/{numero}"):
        return json_resp(404, {"error": "no encontrado"})
    numero = _numero(event)
    if numero is None:
        return json_resp(400, {"error": "Escribe tu número de pedido (solo números, p. ej. 1001)."})

    rutas = {("GET", "/api/pedido/{numero}"), ("POST", "/api/pedido/{numero}/push"),
             ("POST", "/api/pedido/{numero}/qr")}
    if (metodo, recurso) not in rutas:
        return json_resp(405, {"error": "método no permitido"})
    # La clave se revisa antes que cualquier otra cosa (incluido el teléfono).
    p = _pedido_autorizado(numero, _clave(event))
    if p is None:
        return _no_encontrado()

    if metodo == "GET" and recurso == "/api/pedido/{numero}":
        return _estado(p)
    if metodo == "POST" and recurso == "/api/pedido/{numero}/push":
        telefono = re.sub(r"\D", "", str(_cuerpo_json(event).get("telefono") or ""))
        if not pey_client.telefono_valido(telefono):
            return json_resp(400, {"error": "Escribe tu celular a 10 dígitos."})
        return _cobrar(numero, "pn", telefono)
    if metodo == "POST" and recurso == "/api/pedido/{numero}/qr":
        return _cobrar(numero, "qr", None)
    return json_resp(405, {"error": "método no permitido"})
