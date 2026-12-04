"""Lambda CobroAutoFn: cobro push automático al celular del checkout.

La invoca ShopifyWebhookFn de forma asíncrona (InvocationType="Event") con
{"numero": "1001", "telefono": "5512345678"} justo después de guardar un pedido CoDi nuevo.
Usa EXACTAMENTE la misma lógica que POST /api/pedido/{numero}/push (cobros.cobrar):
reserva atómica, un solo cobro activo, límite de cobros, monto del pedido guardado y
liberar el cobro si pey lo rechaza. Si el pedido ya está pagado o ya tiene un cobro activo
(p. ej. el cliente abrió la página primero), no hace nada.

El teléfono solo vive en memoria durante esta invocación: no se guarda ni se loguea.
"""
import cobros
import pedidos
import pey_client
from http_utils import log


def handler(event, context):
    event = event if isinstance(event, dict) else {}
    numero = pedidos.normalizar_pedido(event.get("numero"))
    telefono = pey_client.normalizar_telefono(event.get("telefono"))
    if numero is None or telefono is None:
        log(msg="cobro automático omitido", motivo="datos inválidos", pedido=numero)
        return {"ok": False, "resultado": "datos_invalidos"}

    status, cuerpo = cobros.cobrar(numero, "pn", telefono, origen="automatico")
    if status == 200:
        return {"ok": True, "resultado": "enviado"}
    resultado = {404: "no_existe", 502: "pey_fallo"}.get(status) or cuerpo.get("codigo", "no_permitido")
    if status != 502:  # el 502 ya lo logueó cobros.cobrar
        log(msg="cobro automático omitido", motivo=resultado, pedido=numero)
    return {"ok": False, "resultado": resultado}
