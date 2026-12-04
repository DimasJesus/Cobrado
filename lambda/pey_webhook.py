"""Lambda del webhook de pey (codi.pn.payment_received / codi.qr.payment_received).

1. Verifica la firma Standard Webhooks; si no es válida responde 401 y no hace nada.
2. Idempotencia por transactionId (escritura condicional en DynamoDB).
3. Marca el pedido pagado (pagado_pendiente_shopify) y llama orderMarkAsPaid en Shopify.
   Si Shopify falla, la Lambda de mantenimiento reintenta.
La metadata del aviso trae datos bancarios del pagador: no se guarda ni se loguea.
"""
import json
import time

import clientes
import pedidos
import pey_client
from http_utils import cuerpo_crudo, encabezados, json_resp, log
from signature import InvalidSignature, decode_secret, verify

import config

_secret_key = None
_secret_raw = None


def _get_secret_key() -> bytes:
    """Lee el secreto de SSM (caché de 5 min en config.py)."""
    global _secret_key, _secret_raw
    raw = config.obtener("pey-webhook-secret")["pey-webhook-secret"]
    if raw != _secret_raw:
        _secret_key, _secret_raw = decode_secret(raw), raw
    return _secret_key


def handler(event, context):
    cuerpo = cuerpo_crudo(event)
    try:
        verify(_get_secret_key(), encabezados(event), cuerpo)
    except InvalidSignature as e:
        log(msg="webhook pey rechazado", motivo=str(e))
        return json_resp(401, {"ok": False, "error": "firma inválida"})

    try:
        payload = json.loads(cuerpo or b"{}")
    except json.JSONDecodeError:
        return json_resp(400, {"ok": False, "error": "json inválido"})

    pago = pey_client.datos_minimos_pago(payload)
    tipo_evento = payload.get("type") if isinstance(payload, dict) else None
    if pago is None:
        log(msg="webhook pey ignorado", type=tipo_evento)
        return json_resp(200, {"ok": True, "ignorado": True})
    if not pago["transaction_id"]:
        return json_resp(400, {"ok": False, "error": "falta transactionId"})

    t = pedidos.tabla()
    ref = pago["transaction_id"] if pago["tipo"] == "pn" else pago["codi_qr_id"]
    numero = (pedidos.pedido_por_referencia(t, pago["tipo"], ref)
              or pedidos.normalizar_pedido(pey_client.pedido_en_metadata(payload)))
    ahora = int(time.time())
    resultado = pedidos.registrar_pago(t, numero, pago, ahora)
    log(msg="webhook pey", id=pago["transaction_id"], type=tipo_evento, pedido=numero,
        resultado=resultado)

    if resultado == "nuevo":
        p = pedidos.obtener_pedido(t, numero)
        clientes.sincronizar_con_shopify(t, p, ahora)  # si falla, queda para reintento
    # A pey siempre le respondemos 200 si la firma es válida: los reintentos son nuestros.
    return json_resp(200, {"ok": True, "resultado": resultado})
