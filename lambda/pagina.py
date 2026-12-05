"""Lambda de la página de pago y su pequeña API (todo en español).

GET  /  y  /pagar                    -> página HTML (móvil primero, sin frameworks)
GET  /api/pedido/{numero}?k=...      -> estado del pedido (la página lo consulta cada 3 s)
POST /api/pedido/{numero}/push?k=... -> {"telefono": "5512345678"}: cobro CoDi al celular
POST /api/pedido/{numero}/qr?k=...   -> QR CoDi con vigencia (para pagar desde computadora)

"k" es el "token" del pedido de Shopify (llega en el botón del correo de
confirmación). Sin k, o con k incorrecta, la respuesta es la misma 404 que para un pedido
inexistente: saber el número de pedido no basta. k nunca se loguea.

El monto SIEMPRE sale del pedido guardado (total de Shopify); se ignora cualquier monto
que mande el navegador. Solo se muestran número de pedido, monto, estado y QR.
"""
import html
import json
import os
import secrets
from pathlib import Path

import cobros
import pedidos
import pey_client
from http_utils import cuerpo_crudo, json_resp

_PLANTILLA = (Path(__file__).parent / "pagina.html").read_text(encoding="utf-8")


def _max_cobros() -> int:
    return cobros.max_cobros()


def _comercio() -> str:
    return cobros.comercio()


def _titular_html() -> str:
    """Quién recibe el dinero, como lo muestra el banco (cobraya:titular_cuenta). Vacío: nada."""
    titular = " ".join(os.environ.get("TITULAR_CUENTA", "").split())
    if not titular:
        return ""
    return f'      <p class="titular">En tu banco aparecerá como: {html.escape(titular)}</p>\n'


def _pagina(event) -> dict:
    nonce = secrets.token_urlsafe(16)
    cuerpo = (_PLANTILLA.replace("{{NONCE}}", nonce)
              .replace("{{COMERCIO}}", html.escape(_comercio()))
              .replace("{{MAX_COBROS}}", str(_max_cobros()))
              .replace("{{TITULAR}}", _titular_html()))
    # Tipografía Figtree desde Google Fonts (solo CSS y fuentes; Referrer-Policy no-referrer
    # evita que Google vea la URL con el pedido y la clave k).
    csp = (f"default-src 'none'; script-src 'nonce-{nonce}'; "
           f"style-src 'nonce-{nonce}' https://fonts.googleapis.com; font-src https://fonts.gstatic.com; "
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


NO_ENCONTRADO = cobros.NO_ENCONTRADO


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
    """La lógica vive en cobros.py (compartida con el cobro automático, CobroAutoFn)."""
    status, cuerpo = cobros.cobrar(numero, tipo, telefono, origen="pagina")
    return _no_encontrado() if status == 404 else json_resp(status, cuerpo)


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
        # Misma normalización que el cobro automático: "+52 442 123 4567" -> "4421234567".
        telefono = pey_client.normalizar_telefono(_cuerpo_json(event).get("telefono"))
        if telefono is None:
            return json_resp(400, {"error": "Escribe tu celular a 10 dígitos."})
        return _cobrar(numero, "pn", telefono)
    if metodo == "POST" and recurso == "/api/pedido/{numero}/qr":
        return _cobrar(numero, "qr", None)
    return json_resp(405, {"error": "método no permitido"})
