"""Todo lo que habla con Shopify vive aquí. Para cambiar de plataforma, cambia este módulo.

Fuentes (shopify.dev, consultadas dic 2026):
- Webhooks HTTPS: HMAC-SHA256 del cuerpo crudo con el client secret de la app, en base64,
  encabezado X-Shopify-Hmac-SHA256.
  https://shopify.dev/docs/apps/build/webhooks/subscribe/https
- Token del Admin API con "client credentials grant" (apps del Dev Dashboard instaladas en
  tiendas de la MISMA organización): POST https://{tienda}.myshopify.com/admin/oauth/access_token
  con grant_type=client_credentials, client_id, client_secret (x-www-form-urlencoded).
  Responde access_token, scope, expires_in (86399 s ~ 24 h).
  https://shopify.dev/docs/apps/build/authentication-authorization/access-tokens/client-credentials-grant
- orderMarkAsPaid(input: OrderMarkAsPaidInput!) -> { order, userErrors }, scope write_orders.
  https://shopify.dev/docs/api/admin-graphql/latest/mutations/orderMarkAsPaid
- Versión estable más reciente: 2026-10. https://shopify.dev/docs/api/usage/versioning
- Clave secreta del pedido: el campo "token" del payload de orders/create (32 caracteres).
  Es el mismo que aparece en el enlace del correo de confirmación
  (.../account/orders/<token>/authenticate?key=...). En la tienda real el webhook llega SIN
  "key" en order_status_url, por eso ya no dependemos de ese parámetro.
"""
import base64
import hashlib
import hmac
import json
import re
import time
import urllib.error
import urllib.parse
import urllib.request
from decimal import Decimal, InvalidOperation

from http_utils import log as _log

API_VERSION_DEFAULT = "2026-10"
_DOMINIO = re.compile(r"^[a-z0-9][a-z0-9-]*\.myshopify\.com$")

MUTACION_MARCAR_PAGADO = """
mutation orderMarkAsPaid($input: OrderMarkAsPaidInput!) {
  orderMarkAsPaid(input: $input) {
    order { id displayFinancialStatus }
    userErrors { field message }
  }
}
"""

CONSULTA_ESTADO_PEDIDO = """
query estadoPedido($id: ID!) {
  order(id: $id) { id displayFinancialStatus }
}
"""

MUTACION_CREAR_WEBHOOK = """
mutation webhookSubscriptionCreate($topic: WebhookSubscriptionTopic!, $webhookSubscription: WebhookSubscriptionInput!) {
  webhookSubscriptionCreate(topic: $topic, webhookSubscription: $webhookSubscription) {
    webhookSubscription { id topic uri }
    userErrors { field message }
  }
}
"""


class ShopifyError(Exception):
    """Error al hablar con Shopify. Nunca incluye tokens ni secretos."""


# --- Webhooks ---

def verificar_webhook(client_secret: str, cuerpo: bytes, hmac_header: str | None) -> bool:
    """True si X-Shopify-Hmac-SHA256 coincide con el HMAC del cuerpo crudo."""
    if not client_secret or not hmac_header:
        return False
    esperado = base64.b64encode(
        hmac.new(client_secret.encode("utf-8"), cuerpo, hashlib.sha256).digest()
    )
    return hmac.compare_digest(esperado, hmac_header.strip().encode("utf-8"))


def _normalizar_gateway(nombre: str) -> str:
    return " ".join(str(nombre or "").split()).casefold()


def hash_clave(clave: str) -> str:
    """SHA-256 en hex. Es lo único que se guarda de la clave (nunca la clave en claro)."""
    return hashlib.sha256(clave.encode("utf-8")).hexdigest()


def pedido_desde_webhook(payload: dict, gateway_codi: str) -> dict | None:
    """Extrae SOLO lo necesario de un webhook orders/create.

    Regresa None si el pedido no se pagó con el método manual de CoDi, o si
    el payload no trae "token" (sin clave nadie podría abrir el pedido).
    Del token regresa solo su SHA-256 ("clave_hash"); el token nunca se guarda ni se loguea.
    No toma nombre, correo, teléfono ni dirección del cliente.
    """
    if not isinstance(payload, dict):
        return None
    gateways = {_normalizar_gateway(g) for g in (payload.get("payment_gateway_names") or [])}
    if _normalizar_gateway(gateway_codi) not in gateways:
        return None
    try:
        monto = Decimal(str(payload.get("total_price"))).quantize(Decimal("0.01"))
    except (InvalidOperation, ValueError):
        return None
    numero = payload.get("order_number")
    gid = payload.get("admin_graphql_api_id") or (
        f"gid://shopify/Order/{payload['id']}" if payload.get("id") else None)
    if numero is None or not gid:
        return None
    clave = payload.get("token")
    if not isinstance(clave, str) or not clave.strip():
        _log(msg="pedido CoDi ignorado", motivo="sin token", pedido=str(numero))
        return None
    return {
        "numero": str(numero),
        "monto": monto,
        "moneda": str(payload.get("currency") or ""),
        "shopify_gid": gid,
        "estado_financiero": str(payload.get("financial_status") or ""),
        "clave_hash": hash_clave(clave),
    }


CAMPOS_TELEFONO = (("billing_address", "phone"), ("phone",), ("customer", "phone"),
                   ("shipping_address", "phone"))


def telefono_desde_webhook(payload: dict) -> str | None:
    """Celular del checkout (10 dígitos) para el cobro automático, o None.

    Revisa billing_address.phone, phone, customer.phone y shipping_address.phone en ese
    orden y regresa el PRIMERO que sea un celular válido (normalizado con
    pey_client.normalizar_telefono). Solo vive en memoria: nunca se guarda ni se loguea.
    """
    from pey_client import normalizar_telefono
    if not isinstance(payload, dict):
        return None
    for ruta in CAMPOS_TELEFONO:
        valor = payload
        for llave in ruta:
            valor = valor.get(llave) if isinstance(valor, dict) else None
        telefono = normalizar_telefono(valor)
        if telefono:
            return telefono
    return None


def normalizar_dominio(dominio: str) -> str:
    """Acepta 'mitienda', 'mitienda.myshopify.com' o 'https://mitienda.myshopify.com/'."""
    d = (dominio or "").strip().lower()
    d = re.sub(r"^https?://", "", d).split("/")[0]
    if d and "." not in d:
        d += ".myshopify.com"
    if not _DOMINIO.match(d):
        raise ShopifyError("shop-domain debe ser del tipo mitienda.myshopify.com")
    return d


# --- Admin API (GraphQL) ---

class ShopifyClient:
    def __init__(self, dominio: str, client_id: str, client_secret: str,
                 api_version: str = API_VERSION_DEFAULT, timeout: float = 10.0,
                 opener=None, clock=time.time):
        self.dominio = normalizar_dominio(dominio)
        self._client_id = client_id
        self._client_secret = client_secret
        self.api_version = api_version
        self._timeout = timeout
        self._open = opener or urllib.request.urlopen
        self._clock = clock
        self._token = None
        self._token_vence = 0.0

    def _peticion(self, url: str, data: bytes, headers: dict) -> dict:
        req = urllib.request.Request(url, data=data, method="POST", headers=headers)
        try:
            with self._open(req, timeout=self._timeout) as resp:
                return json.loads(resp.read() or b"{}")
        except urllib.error.HTTPError as e:
            raise ShopifyError(f"Shopify respondió {e.code}") from None
        except (urllib.error.URLError, TimeoutError, OSError) as e:
            raise ShopifyError(f"no se pudo conectar con Shopify: {type(e).__name__}") from None

    def token(self) -> str:
        """Token del Admin API (client credentials). Se reutiliza hasta 60 s antes de vencer."""
        ahora = self._clock()
        if self._token and ahora < self._token_vence - 60:
            return self._token
        r = self._peticion(
            f"https://{self.dominio}/admin/oauth/access_token",
            urllib.parse.urlencode({
                "grant_type": "client_credentials",
                "client_id": self._client_id,
                "client_secret": self._client_secret,
            }).encode("utf-8"),
            {"Content-Type": "application/x-www-form-urlencoded", "Accept": "application/json"},
        )
        if not r.get("access_token"):
            raise ShopifyError("Shopify no regresó access_token")
        self._token = r["access_token"]
        self._token_vence = ahora + int(r.get("expires_in") or 86399)
        return self._token

    def graphql(self, query: str, variables: dict) -> dict:
        r = self._peticion(
            f"https://{self.dominio}/admin/api/{self.api_version}/graphql.json",
            json.dumps({"query": query, "variables": variables}).encode("utf-8"),
            {
                "Content-Type": "application/json",
                "Accept": "application/json",
                "X-Shopify-Access-Token": self.token(),
            },
        )
        if r.get("errors"):
            msgs = "; ".join(str(e.get("message", e)) if isinstance(e, dict) else str(e)
                             for e in (r["errors"] if isinstance(r["errors"], list) else [r["errors"]]))
            raise ShopifyError(f"error GraphQL: {msgs}")
        return r.get("data") or {}

    def marcar_pagado(self, order_gid: str) -> str:
        """Ejecuta orderMarkAsPaid. Regresa el displayFinancialStatus final.

        Idempotente: si Shopify responde userErrors (p. ej. "Order cannot be marked as paid."
        porque ya estaba pagado), consulta el pedido; si ya está PAID lo damos por bueno (no se
        reintenta). Si sigue sin pagar (p. ej. pedido cancelado), lanza ShopifyError.
        """
        data = self.graphql(MUTACION_MARCAR_PAGADO, {"input": {"id": order_gid}})
        res = data.get("orderMarkAsPaid") or {}
        errores = res.get("userErrors") or []
        if not errores:
            return ((res.get("order") or {}).get("displayFinancialStatus")) or "PAID"
        estado = ((self.graphql(CONSULTA_ESTADO_PEDIDO, {"id": order_gid}).get("order") or {})
                  .get("displayFinancialStatus"))
        if estado == "PAID":
            return estado
        raise ShopifyError("orderMarkAsPaid: " + "; ".join(e.get("message", "") for e in errores))

    def crear_webhook(self, topic: str, uri: str) -> dict:
        """webhookSubscriptionCreate(topic, webhookSubscription: {uri}). Lo usa scripts/registrar_webhook.py.

        Los webhooks creados por la app se firman con el client secret de la app.
        https://shopify.dev/docs/api/admin-graphql/latest/mutations/webhookSubscriptionCreate
        """
        data = self.graphql(MUTACION_CREAR_WEBHOOK, {"topic": topic, "webhookSubscription": {"uri": uri}})
        res = data.get("webhookSubscriptionCreate") or {}
        if res.get("userErrors"):
            raise ShopifyError("webhookSubscriptionCreate: "
                               + "; ".join(e.get("message", "") for e in res["userErrors"]))
        return res.get("webhookSubscription") or {}
