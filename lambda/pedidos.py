"""Pedidos y pagos en DynamoDB (una sola tabla, llave "pk").

Tipos de registro:
  PEDIDO#<numero>   el pedido (monto de Shopify, estado, cobro activo)
  PN#<transactionId> / QR#<codiQrId>   de qué pedido es cada cobro de pey
  PEYTX#<transactionId>   idempotencia: cada pago de pey se procesa una sola vez

Índice "PorEstado" (disperso): gsi_estado + gsi_vence, solo en pedidos con trabajo pendiente
(cobro activo que puede vencer, o pago que falta marcar en Shopify).
No se guardan nombre, correo, teléfono ni datos bancarios.
El pedido guarda "clave_hash": SHA-256 del "token" del pedido de Shopify. Sin esa clave
(parámetro "k" de la página) no se puede ver el pedido ni mandar cobros.
"""
import hashlib
import hmac
import os
import re
import time
import uuid
from decimal import Decimal

from boto3.dynamodb.conditions import Key
from botocore.exceptions import ClientError

# Estados del pedido
PENDIENTE = "pendiente"                      # guardado, sin cobro activo
COBRO_ENVIADO = "cobro_enviado"              # push o QR activo, esperando pago
VENCIDO = "vencido"                          # el cobro venció sin pago: se puede reintentar
PAGADO_PENDIENTE_SHOPIFY = "pagado_pendiente_shopify"  # cobrado; falta orderMarkAsPaid
PAGADO = "pagado"                            # cobrado y marcado en Shopify
ERROR_SHOPIFY = "error_shopify"              # cobrado; Shopify falló demasiadas veces: revisar a mano
REVISAR_MONTO = "revisar_monto"              # llegó un pago con monto distinto: revisar a mano

ESTADOS_PAGADOS = {PAGADO_PENDIENTE_SHOPIFY, PAGADO, ERROR_SHOPIFY}
INDICE = "PorEstado"
TTL_SEGUNDOS = 180 * 24 * 3600  # los registros se borran solos a los 180 días
CENTAVO = Decimal("0.01")

_tabla = None


class CobroNoPermitido(Exception):
    """No se puede crear otro cobro (motivo legible para el cliente)."""

    def __init__(self, mensaje: str, codigo: str):
        super().__init__(mensaje)
        self.codigo = codigo


def tabla():
    global _tabla
    if _tabla is None:
        import boto3
        _tabla = boto3.resource("dynamodb").Table(os.environ["TABLE_NAME"])
    return _tabla


def reiniciar():  # para pruebas
    global _tabla
    _tabla = None


def normalizar_pedido(texto) -> str | None:
    """'#1001 ' -> '1001'. Regresa None si no es un número de pedido válido."""
    if texto is None:
        return None
    numero = str(texto).strip().lstrip("#")
    return numero if re.fullmatch(r"[0-9]{1,12}", numero) else None


def _pk(numero: str) -> str:
    return f"PEDIDO#{numero}"


def _es_condicional(e: ClientError) -> bool:
    """True solo si falló una condición (no por otros errores)."""
    codigo = e.response["Error"]["Code"]
    if codigo == "ConditionalCheckFailedException":
        return True
    if codigo == "TransactionCanceledException":
        razones = [r.get("Code") for r in e.response.get("CancellationReasons") or []]
        return "ConditionalCheckFailed" in razones and all(
            r in ("ConditionalCheckFailed", "None", None) for r in razones)
    return False


# --- Pedidos ---

def guardar_pedido_nuevo(t, pedido: dict, ahora: int) -> bool:
    """Guarda el pedido como pendiente. False si ya existía (Shopify reintenta webhooks)."""
    item = {
        "pk": _pk(pedido["numero"]),
        "numero": pedido["numero"],
        "monto": Decimal(pedido["monto"]).quantize(CENTAVO),
        "moneda": pedido["moneda"],
        "shopify_gid": pedido["shopify_gid"],
        "clave_hash": pedido["clave_hash"],
        "estado": PENDIENTE,
        "cobros": 0,
        "creado": ahora,
        "actualizado": ahora,
        "ttl": ahora + TTL_SEGUNDOS,
    }
    try:
        t.put_item(Item=item, ConditionExpression="attribute_not_exists(pk)")
        return True
    except ClientError as e:
        if _es_condicional(e):
            return False
        raise


def obtener_pedido(t, numero: str) -> dict | None:
    return t.get_item(Key={"pk": _pk(numero)}, ConsistentRead=True).get("Item")


_HASH_VACIO = "0" * 64


def clave_valida(pedido: dict | None, clave: str | None) -> bool:
    """True si `clave` (el "token" del pedido de Shopify) corresponde al pedido.

    Compara SHA-256 en tiempo constante. Si el pedido no existe o no tiene clave_hash
    también se hace la comparación (contra un hash vacío) y se regresa False.
    """
    guardado = str((pedido or {}).get("clave_hash") or "")
    calculado = hashlib.sha256(str(clave or "").encode("utf-8")).hexdigest()
    iguales = hmac.compare_digest(calculado.encode(), (guardado or _HASH_VACIO).encode())
    return bool(pedido) and bool(clave) and bool(guardado) and iguales


# --- Cobros (push / QR) ---

def reservar_cobro(t, numero: str, tipo: str, ahora: int, vigencia: int, max_cobros: int) -> dict:
    """Aparta un cobro de forma atómica ANTES de llamar a pey.

    Solo se permite si no hay otro cobro activo, el pedido no está pagado y no se ha
    llegado al límite de cobros por pedido. Regresa el pedido actualizado.
    """
    reserva = uuid.uuid4().hex
    vence = ahora + vigencia
    try:
        r = t.update_item(
            Key={"pk": _pk(numero)},
            UpdateExpression=(
                "SET estado = :env, cobro_tipo = :tipo, cobro_id = :res, cobro_expira = :vence, "
                "gsi_estado = :env, gsi_vence = :vence, actualizado = :ahora "
                "REMOVE qr_imagen, qr_texto, cobro_error, cobro_ref ADD cobros :uno"
            ),
            ConditionExpression=(
                "attribute_exists(pk) AND cobros < :max AND "
                "(estado IN (:pend, :venc) OR (estado = :env AND cobro_expira < :ahora))"
            ),
            ExpressionAttributeValues={
                ":env": COBRO_ENVIADO, ":pend": PENDIENTE, ":venc": VENCIDO, ":tipo": tipo,
                ":res": reserva, ":vence": vence, ":ahora": ahora, ":uno": 1, ":max": max_cobros,
            },
            ReturnValues="ALL_NEW",
        )
        return r["Attributes"]
    except ClientError as e:
        if not _es_condicional(e):
            raise
    p = obtener_pedido(t, numero)
    if p is None:
        raise CobroNoPermitido("No encontramos ese pedido.", "no_existe")
    if p["estado"] in ESTADOS_PAGADOS or p["estado"] == REVISAR_MONTO:
        raise CobroNoPermitido("Este pedido ya tiene un pago registrado.", "pagado")
    if p.get("cobros", 0) >= max_cobros:
        raise CobroNoPermitido("Se alcanzó el límite de intentos de cobro para este pedido. "
                               "Contacta a la tienda.", "limite")
    raise CobroNoPermitido("Ya hay un cobro activo. Espera a que venza para pedir otro.", "activo")


def registrar_referencia(t, numero: str, reserva_id: str, tipo: str, ref: str, ahora: int,
                         qr_texto: str | None = None, qr_imagen: str | None = None) -> None:
    """Guarda de qué pedido es el cobro (PN#tx o QR#idc) y los datos del QR para la página."""
    prefijo = "PN" if tipo == "pn" else "QR"
    t.put_item(Item={"pk": f"{prefijo}#{ref}", "pedido": numero, "creado": ahora,
                     "ttl": ahora + TTL_SEGUNDOS})
    expr = "SET cobro_ref = :ref, actualizado = :ahora"
    vals = {":ref": ref, ":ahora": ahora, ":res": reserva_id}
    if qr_texto:
        expr += ", qr_texto = :qt"
        vals[":qt"] = qr_texto
    if qr_imagen:
        expr += ", qr_imagen = :qi"
        vals[":qi"] = qr_imagen
    try:
        t.update_item(Key={"pk": _pk(numero)}, UpdateExpression=expr,
                      ConditionExpression="cobro_id = :res", ExpressionAttributeValues=vals)
    except ClientError as e:
        if not _es_condicional(e):  # p. ej. ya se pagó en el inter: no pasa nada
            raise


def liberar_cobro(t, numero: str, reserva_id: str, mensaje: str, ahora: int) -> None:
    """pey rechazó el cobro: el pedido vuelve a pendiente (el intento sí cuenta para el límite)."""
    try:
        t.update_item(
            Key={"pk": _pk(numero)},
            UpdateExpression=("SET estado = :pend, cobro_error = :msg, actualizado = :ahora "
                              "REMOVE gsi_estado, gsi_vence, cobro_expira"),
            ConditionExpression="cobro_id = :res AND estado = :env",
            ExpressionAttributeValues={":pend": PENDIENTE, ":msg": mensaje, ":ahora": ahora,
                                       ":res": reserva_id, ":env": COBRO_ENVIADO},
        )
    except ClientError as e:
        if not _es_condicional(e):
            raise


def _consultar_indice(t, estado: str, hasta: int):
    kwargs = {"IndexName": INDICE,
              "KeyConditionExpression": Key("gsi_estado").eq(estado) & Key("gsi_vence").lt(hasta)}
    while True:
        r = t.query(**kwargs)
        yield from r.get("Items", [])
        if "LastEvaluatedKey" not in r:
            return
        kwargs["ExclusiveStartKey"] = r["LastEvaluatedKey"]


def marcar_vencidos(t, ahora: int) -> int:
    """Pasa a 'vencido' los cobros activos cuya vigencia ya terminó. Regresa cuántos."""
    n = 0
    for p in _consultar_indice(t, COBRO_ENVIADO, ahora):
        try:
            t.update_item(
                Key={"pk": p["pk"]},
                UpdateExpression=("SET estado = :venc, actualizado = :ahora "
                                  "REMOVE gsi_estado, gsi_vence, qr_imagen, qr_texto"),
                ConditionExpression="estado = :env AND cobro_id = :res AND cobro_expira < :ahora",
                ExpressionAttributeValues={":venc": VENCIDO, ":ahora": ahora,
                                           ":env": COBRO_ENVIADO, ":res": p["cobro_id"]},
            )
            n += 1
        except ClientError as e:
            if not _es_condicional(e):
                raise
    return n


# --- Pagos (webhook de pey) ---

def pedido_por_referencia(t, tipo: str, ref: str | None) -> str | None:
    if not ref:
        return None
    prefijo = "PN" if tipo == "pn" else "QR"
    item = t.get_item(Key={"pk": f"{prefijo}#{ref}"}).get("Item")
    return item["pedido"] if item else None


def registrar_pago(t, numero: str | None, pago: dict, ahora: int) -> str:
    """Registra un pago de pey UNA sola vez (escritura condicional por transactionId).

    Regresa: "nuevo" (marcado pagado, falta Shopify), "revisar" (monto distinto),
    "duplicado" (ya se había procesado), "extra" (pedido ya pagado: segundo pago),
    "sin_pedido" (no sabemos de qué pedido es).
    """
    tx_id = pago["transaction_id"]
    registro = {"pk": f"PEYTX#{tx_id}", "pedido": numero or "", "tipo": pago["tipo"],
                "monto": pago["monto"], "recibido": ahora, "ttl": ahora + TTL_SEGUNDOS}
    pedido = obtener_pedido(t, numero) if numero else None

    def _solo_registro(resultado: str) -> bool:
        try:
            t.put_item(Item={**registro, "resultado": resultado},
                       ConditionExpression="attribute_not_exists(pk)")
            return True
        except ClientError as e:
            if _es_condicional(e):
                return False
            raise

    if pedido is None:
        return "sin_pedido" if _solo_registro("sin_pedido") else "duplicado"

    monto_ok = pago["monto"] is not None and pago["monto"] == Decimal(pedido["monto"]).quantize(CENTAVO)
    if monto_ok:
        estado, resultado = PAGADO_PENDIENTE_SHOPIFY, "nuevo"
        expr = ("SET estado = :e, pago_tx = :tx, pago_monto = :m, pagado_en = :ahora, "
                "gsi_estado = :e, gsi_vence = :ahora, actualizado = :ahora, intentos_shopify = :cero "
                "REMOVE cobro_expira, qr_imagen, qr_texto")
        vals = {":cero": 0}
    else:
        estado, resultado = REVISAR_MONTO, "revisar"
        expr = ("SET estado = :e, pago_tx = :tx, pago_monto = :m, pagado_en = :ahora, "
                "actualizado = :ahora REMOVE gsi_estado, gsi_vence, cobro_expira, qr_imagen, qr_texto")
        vals = {}
    vals.update({":e": estado, ":tx": tx_id, ":m": pago["monto"] if pago["monto"] is not None else Decimal(0),
                 ":ahora": ahora, ":pend": PENDIENTE, ":env": COBRO_ENVIADO, ":venc": VENCIDO})

    # t.meta.client es el cliente del "resource": acepta tipos de Python (Decimal, str...).
    try:
        t.meta.client.transact_write_items(TransactItems=[
            {"Put": {"TableName": t.name, "Item": {**registro, "resultado": resultado},
                     "ConditionExpression": "attribute_not_exists(pk)"}},
            {"Update": {"TableName": t.name, "Key": {"pk": _pk(numero)},
                        "UpdateExpression": expr,
                        # Un pago tardío de un cobro "vencido" también se acepta.
                        "ConditionExpression": "estado IN (:pend, :env, :venc)",
                        "ExpressionAttributeValues": vals}},
        ])
        return resultado
    except ClientError as e:
        if not _es_condicional(e):
            raise
    # Falló una condición: o ya procesamos este transactionId, o el pedido ya estaba pagado.
    if t.get_item(Key={"pk": f"PEYTX#{tx_id}"}, ConsistentRead=True).get("Item"):
        return "duplicado"
    if not _solo_registro("extra"):
        return "duplicado"
    t.update_item(Key={"pk": _pk(numero)}, UpdateExpression="ADD pagos_extra :uno",
                  ExpressionAttributeValues={":uno": 1})
    return "extra"


# --- Sincronización con Shopify ---

def pendientes_shopify(t, ahora: int):
    return list(_consultar_indice(t, PAGADO_PENDIENTE_SHOPIFY, ahora + 1))


def marcar_sincronizado(t, numero: str, ahora: int) -> None:
    try:
        t.update_item(
            Key={"pk": _pk(numero)},
            UpdateExpression="SET estado = :pag, actualizado = :ahora REMOVE gsi_estado, gsi_vence",
            ConditionExpression="estado = :pps",
            ExpressionAttributeValues={":pag": PAGADO, ":pps": PAGADO_PENDIENTE_SHOPIFY, ":ahora": ahora},
        )
    except ClientError as e:
        if not _es_condicional(e):
            raise


def registrar_fallo_shopify(t, numero: str, ahora: int, max_intentos: int) -> int:
    """Suma un intento fallido. Al llegar a max_intentos pasa a error_shopify (revisar a mano)."""
    r = t.update_item(Key={"pk": _pk(numero)},
                      UpdateExpression="SET actualizado = :ahora ADD intentos_shopify :uno",
                      ExpressionAttributeValues={":uno": 1, ":ahora": ahora},
                      ReturnValues="ALL_NEW")
    intentos = int(r["Attributes"].get("intentos_shopify", 0))
    if intentos >= max_intentos:
        try:
            t.update_item(
                Key={"pk": _pk(numero)},
                UpdateExpression="SET estado = :err REMOVE gsi_estado, gsi_vence",
                ConditionExpression="estado = :pps",
                ExpressionAttributeValues={":err": ERROR_SHOPIFY, ":pps": PAGADO_PENDIENTE_SHOPIFY},
            )
        except ClientError as e:
            if not _es_condicional(e):
                raise
    return intentos


# --- Lo que ve el cliente ---

def vista_publica(p: dict, ahora: int, max_cobros: int) -> dict:
    """SOLO número de pedido, monto, estado y el cobro activo. Nunca datos del cliente."""
    estado = p["estado"]
    activo = estado == COBRO_ENVIADO and int(p.get("cobro_expira", 0)) > ahora
    if estado in ESTADOS_PAGADOS:
        publico = "pagado"
    elif estado == REVISAR_MONTO:
        publico = "revisando"
    elif activo:
        publico = "esperando"
    elif estado == COBRO_ENVIADO or estado == VENCIDO:
        publico = "vencido"
    else:
        publico = "pendiente"
    v = {
        "pedido": p["numero"],
        "monto": f"{Decimal(p['monto']).quantize(CENTAVO):.2f}",
        "moneda": p.get("moneda", "MXN"),
        "estado": publico,
        "intentos_restantes": max(0, max_cobros - int(p.get("cobros", 0))),
    }
    if activo:
        v["cobro_tipo"] = p.get("cobro_tipo")
        v["segundos_restantes"] = int(p["cobro_expira"]) - ahora
        if p.get("cobro_tipo") == "qr" and p.get("qr_imagen"):
            v["qr_imagen"] = p["qr_imagen"]
    if publico == "pagado":
        # True solo cuando Shopify ya lo marcó como pagado; si no, la página dice que la tienda lo confirmará.
        v["en_tienda"] = estado == PAGADO
    if publico == "pendiente" and p.get("cobro_error"):
        v["mensaje"] = p["cobro_error"]
    return v


def ahora() -> int:
    return int(time.time())
