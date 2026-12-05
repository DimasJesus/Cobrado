"""Lógica ÚNICA para crear un cobro de pey (push al celular o QR) para un pedido guardado.

La usan:
- pagina.py     (POST /api/pedido/{numero}/push y /qr, cuando el cliente abre la página)
- cobro_auto.py (CobroAutoFn: cobro push automático al recibir el webhook orders/create)

Reglas (las mismas para los dos caminos):
- reservar_cobro aparta el cobro de forma atómica ANTES de llamar a pey: un solo cobro activo,
  nada si el pedido ya está pagado, y máximo MAX_COBROS_POR_PEDIDO intentos.
- El monto SIEMPRE sale del pedido guardado (total de Shopify).
- Si pey rechaza el cobro, liberar_cobro regresa el pedido a pendiente (el intento cuenta).
- El teléfono nunca se guarda ni se loguea.
"""
import os

import clientes
import config
import pedidos
import pey_client
from http_utils import log

VIGENCIA_PUSH = pey_client.EXPIRACION_MINIMA        # 360 s: lo que dura el cobro en el banco
MARGEN_VENCIMIENTO = 30                              # lo marcamos vencido un poco después
VIGENCIA_QR = int(os.environ.get("VIGENCIA_QR", "600"))  # NUNCA 0 (sería pagable varias veces)

NO_ENCONTRADO = "No encontramos ese pedido. Revisa el número."


def max_cobros() -> int:
    return int(os.environ.get("MAX_COBROS_POR_PEDIDO", "5"))


def comercio() -> str:
    return os.environ.get("COMERCIO_NOMBRE", "la tienda")


# Lo que alcanzan a mostrar algunos bancos (BBVA muestra solo los últimos ~19 caracteres:
# "Pedido 1008 Hilo Norte" se veía como "ido 1008 Hilo Norte").
LARGO_CONCEPTO_BANCO = 19


def concepto(numero: str) -> str:
    """"{comercio} #{numero}", máximo 19 caracteres. Si no cabe se recorta el nombre del
    comercio, nunca el número: "Hilo Norte #1008"; "La Tienda de la Esquina" -> "La Tienda de #1008"."""
    sufijo = f"#{numero}"
    espacio = LARGO_CONCEPTO_BANCO - len(sufijo) - 1  # -1 por el espacio entre nombre y número
    nombre = " ".join(comercio().split())[:max(0, espacio)].rstrip()
    return f"{nombre} {sufijo}" if nombre else sufijo


def cobrar(numero: str, tipo: str, telefono: str | None, origen: str = "pagina") -> tuple[int, dict]:
    """Crea el cobro. Regresa (status HTTP, cuerpo) para que la página lo responda tal cual:
    200 cobro enviado, 404 no existe, 409 no permitido (pagado/activo/límite), 502 pey falló.
    En 409 el cuerpo trae "codigo": "pagado", "activo" o "limite".
    """
    t = pedidos.tabla()
    ahora = pedidos.ahora()
    vigencia = VIGENCIA_PUSH + MARGEN_VENCIMIENTO if tipo == "pn" else VIGENCIA_QR
    try:
        p = pedidos.reservar_cobro(t, numero, tipo, ahora, vigencia, max_cobros())
    except pedidos.CobroNoPermitido as e:
        if e.codigo == "no_existe":
            return 404, {"error": NO_ENCONTRADO}
        cuerpo = {"error": str(e), "codigo": e.codigo}
        actual = pedidos.obtener_pedido(t, numero)
        if actual:
            cuerpo["pedido"] = pedidos.vista_publica(actual, ahora, max_cobros())
        return 409, cuerpo

    metadata = {"pedido": numero, "origen": "cobraya"}
    try:
        api = clientes.pey()
        if tipo == "pn":
            r = api.cobro_push(p["monto"], telefono, concepto(numero), metadata,
                               num_ref=pey_client.num_ref_para(numero), expiracion=VIGENCIA_PUSH)
            pedidos.registrar_referencia(t, numero, p["cobro_id"], "pn", r["transactionId"], ahora)
        else:
            r = api.crear_qr(p["monto"], concepto(numero), metadata,
                             num_ref=pey_client.num_ref_para(numero), expiracion=VIGENCIA_QR)
            pedidos.registrar_referencia(t, numero, p["cobro_id"], "qr", r["id"], ahora,
                                         qr_texto=r.get("qrString"), qr_imagen=r.get("qrImage"))
    except (pey_client.PeyError, config.ConfigError, ValueError) as e:
        # Sin teléfono ni API key en el log: solo el tipo de error de pey.
        log(msg="cobro rechazado", pedido=numero, tipo=tipo, origen=origen,
            status=getattr(e, "status", None), error_tipo=getattr(e, "tipo", None),
            request_id=getattr(e, "request_id", None))
        mensaje = "No pudimos generar el cobro. Intenta de nuevo en un momento."
        if getattr(e, "tipo", None) == "INVALID_PARAMETER" and tipo == "pn":
            mensaje = "Revisa tu número de celular (debe estar registrado en CoDi en tu app bancaria)."
        pedidos.liberar_cobro(t, numero, p["cobro_id"], mensaje, ahora)
        return 502, {"error": mensaje}

    log(msg="cobro enviado", pedido=numero, tipo=tipo, origen=origen)
    actual = pedidos.obtener_pedido(t, numero)
    return 200, pedidos.vista_publica(actual, pedidos.ahora(), max_cobros())
