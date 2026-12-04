"""Lambda programada (EventBridge, cada minuto).

1. Vence los cobros sin pagar (pey no manda evento de vencimiento ni de rechazo).
2. Reintenta orderMarkAsPaid de los pedidos en pagado_pendiente_shopify.
"""
import clientes
import pedidos
from http_utils import log


def handler(event, context):
    t = pedidos.tabla()
    ahora = pedidos.ahora()
    vencidos = pedidos.marcar_vencidos(t, ahora)
    ok = fallidos = 0
    for p in pedidos.pendientes_shopify(t, ahora):
        if clientes.sincronizar_con_shopify(t, p, ahora):
            ok += 1
        else:
            fallidos += 1
    resumen = {"vencidos": vencidos, "shopify_ok": ok, "shopify_fallidos": fallidos}
    if vencidos or ok or fallidos:
        log(msg="mantenimiento", **resumen)
    return resumen
