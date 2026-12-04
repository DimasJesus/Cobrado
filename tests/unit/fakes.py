"""Servidores HTTP falsos para pey y Shopify (no sale nada a internet)."""
import io
import json
import urllib.error
import urllib.parse


class _Resp:
    def __init__(self, data: dict):
        self._b = json.dumps(data).encode()

    def read(self):
        return self._b

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def http_error(url: str, code: int, data: dict):
    return urllib.error.HTTPError(url, code, "error", {}, io.BytesIO(json.dumps(data).encode()))


class FakeOpener:
    """Opener para urllib: guarda cada petición y responde con lo que diga `responder`."""

    def __init__(self, responder):
        self.responder = responder
        self.peticiones = []

    def __call__(self, req, timeout=None):
        cuerpo = req.data or b""
        ct = req.get_header("Content-type") or ""
        if "json" in ct:
            datos = json.loads(cuerpo)
        else:
            datos = dict(urllib.parse.parse_qsl(cuerpo.decode()))
        p = {"url": req.full_url, "headers": dict(req.header_items()), "datos": datos}
        self.peticiones.append(p)
        r = self.responder(p)
        if isinstance(r, Exception):
            raise r
        return _Resp(r)


def shopify_responder(marcar_ok=True, ya_pagado=False, token="tok_falso"):
    """Responde como Shopify: token por client credentials y GraphQL."""
    def responder(p):
        if p["url"].endswith("/admin/oauth/access_token"):
            return {"access_token": token, "scope": "read_orders,write_orders", "expires_in": 86399}
        q = p["datos"]["query"]
        if "orderMarkAsPaid" in q:
            if not marcar_ok:
                return http_error(p["url"], 503, {"errors": "no disponible"})
            if ya_pagado:
                return {"data": {"orderMarkAsPaid": {"order": None, "userErrors": [
                    {"field": None, "message": "Order cannot be marked as paid."}]}}}
            return {"data": {"orderMarkAsPaid": {"order": {
                "id": p["datos"]["variables"]["input"]["id"], "displayFinancialStatus": "PAID"},
                "userErrors": []}}}
        if "estadoPedido" in q:
            return {"data": {"order": {"id": p["datos"]["variables"]["id"],
                                       "displayFinancialStatus": "PAID" if ya_pagado else "PENDING"}}}
        if "webhookSubscriptionCreate" in q:
            v = p["datos"]["variables"]
            return {"data": {"webhookSubscriptionCreate": {"webhookSubscription": {
                "id": "gid://shopify/WebhookSubscription/1", "topic": v["topic"],
                "uri": v["webhookSubscription"]["uri"]}, "userErrors": []}}}
        raise AssertionError("consulta inesperada")
    return responder
