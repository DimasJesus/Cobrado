"""Lambda del webhook orders/create de Shopify.

1. Verifica X-Shopify-Hmac-SHA256 con el client secret (401 si no coincide).
2. Si el pedido se pagó con el método manual de CoDi, lo guarda como pendiente.
   Shopify reintenta webhooks: guardarlo dos veces no hace nada (escritura condicional).
"""
import json
import os

import config
import pedidos
import shopify_client
from http_utils import cuerpo_crudo, encabezados, json_resp, log


def handler(event, context):
    cuerpo = cuerpo_crudo(event)  # decodifica base64 si API Gateway lo mandó así
    h = encabezados(event)
    secreto = config.obtener("shopify-client-secret")["shopify-client-secret"]
    if not shopify_client.verificar_webhook(secreto, cuerpo, h.get("x-shopify-hmac-sha256")):
        log(msg="webhook shopify rechazado", motivo="hmac inválido")
        return json_resp(401, {"ok": False, "error": "firma inválida"})

    topic = h.get("x-shopify-topic")
    if topic and topic != "orders/create":
        return json_resp(200, {"ok": True, "ignorado": "topic"})
    try:
        payload = json.loads(cuerpo or b"{}")
    except json.JSONDecodeError:
        return json_resp(400, {"ok": False, "error": "json inválido"})

    pedido = shopify_client.pedido_desde_webhook(payload, os.environ["CODI_GATEWAY_NAME"])
    if pedido is None:
        return json_resp(200, {"ok": True, "ignorado": "no es CoDi"})
    if pedido["moneda"] != "MXN" or pedido["monto"] <= 0 or pedido["estado_financiero"] == "paid":
        log(msg="pedido CoDi ignorado", pedido=pedido["numero"], moneda=pedido["moneda"])
        return json_resp(200, {"ok": True, "ignorado": "moneda/monto/estado"})

    nuevo = pedidos.guardar_pedido_nuevo(pedidos.tabla(), pedido, pedidos.ahora())
    log(msg="pedido guardado" if nuevo else "pedido ya existía", pedido=pedido["numero"])
    return json_resp(200, {"ok": True})
