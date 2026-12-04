"""Lambda del webhook orders/create de Shopify.

1. Verifica X-Shopify-Hmac-SHA256 con el client secret (401 si no coincide).
2. Si el pedido se pagó con el método manual de CoDi, lo guarda como pendiente.
   Shopify reintenta webhooks: guardarlo dos veces no hace nada (escritura condicional).
3. Cobro automático: si el pedido es NUEVO (no un reintento) y el checkout trae un celular
   válido, invoca CobroAutoFn de forma asíncrona (InvocationType="Event") con
   {"numero", "telefono"} y responde 200 de inmediato. Shopify espera ~5 s y el cobro a pey
   tarda ~6 s, por eso aquí NUNCA se llama a pey.
   El teléfono solo viaja en esa invocación: no se guarda en DynamoDB ni se loguea.
   Sin celular válido (o si la invocación falla) el pedido queda igual y el cliente paga
   desde la página /pagar del correo.
"""
import json
import os

import config
import pedidos
import shopify_client
from http_utils import cuerpo_crudo, encabezados, json_resp, log

_lambda = None


def _cliente_lambda():
    global _lambda
    if _lambda is None:
        import boto3
        from botocore.config import Config
        _lambda = boto3.client("lambda", config=Config(
            connect_timeout=2, read_timeout=3, retries={"max_attempts": 2}))
    return _lambda


def _cobro_automatico(numero: str, payload: dict) -> None:
    """Pide el cobro push en segundo plano. Nunca lanza: el webhook siempre responde 200."""
    funcion = os.environ.get("COBRO_AUTO_FN")
    if not funcion:  # cobraya:cobro_automatico = false
        return
    telefono = shopify_client.telefono_desde_webhook(payload)
    if telefono is None:
        log(msg="cobro automático omitido", motivo="sin teléfono válido", pedido=numero)
        return
    try:
        _cliente_lambda().invoke(
            FunctionName=funcion, InvocationType="Event",
            Payload=json.dumps({"numero": numero, "telefono": telefono}).encode("utf-8"))
    except Exception as e:  # noqa: BLE001 - sin el teléfono en el log
        log(msg="cobro automático no se pudo invocar", pedido=numero, error=type(e).__name__)
        return
    log(msg="cobro automático solicitado", pedido=numero)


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
    if nuevo:  # en reintentos de Shopify no se vuelve a cobrar
        _cobro_automatico(pedido["numero"], payload)
    return json_resp(200, {"ok": True})
