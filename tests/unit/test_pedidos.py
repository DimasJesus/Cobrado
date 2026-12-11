"""Pruebas de la lógica de pedidos en DynamoDB (simulada con moto)."""
import hashlib
from decimal import Decimal

import pytest

import pedidos

AHORA = 1_800_000_000
CLAVE_HASH = hashlib.sha256(b"clave-secreta").hexdigest()


def nuevo(t, numero="1001", monto="199.90"):
    assert pedidos.guardar_pedido_nuevo(t, {"numero": numero, "monto": Decimal(monto), "moneda": "MXN",
                                            "shopify_gid": f"gid://shopify/Order/{numero}",
                                            "clave_hash": CLAVE_HASH}, AHORA)


def pago(tx="01TX", monto="199.90", tipo="pn"):
    return {"tipo": tipo, "transaction_id": tx, "codi_qr_id": None, "monto": Decimal(monto)}


@pytest.mark.parametrize("entrada,esperado", [
    ("1001", "1001"), ("#1001", "1001"), ("  #1001 ", "1001"), ("##1001", "1001"), (1001, "1001"),
    ("", None), ("#", None), ("abc", None), ("10 01", None), ("1001; DROP", None), (None, None),
    ("1234567890123", None),
])
def test_normalizar_pedido(entrada, esperado):
    assert pedidos.normalizar_pedido(entrada) == esperado


def test_guardar_pedido_es_idempotente(aws):
    nuevo(aws)
    assert not pedidos.guardar_pedido_nuevo(aws, {"numero": "1001", "monto": Decimal("1"), "moneda": "MXN",
                                                  "shopify_gid": "x", "clave_hash": "y"}, AHORA)
    assert pedidos.obtener_pedido(aws, "1001")["monto"] == Decimal("199.90")


def test_clave_valida(aws):
    nuevo(aws)
    p = pedidos.obtener_pedido(aws, "1001")
    assert p["clave_hash"] == CLAVE_HASH
    assert pedidos.clave_valida(p, "clave-secreta")
    for mala in ("clave-secretA", "clave-secret", "", None, CLAVE_HASH):
        assert not pedidos.clave_valida(p, mala)
    assert not pedidos.clave_valida(None, "clave-secreta")
    assert not pedidos.clave_valida({**p, "clave_hash": ""}, "clave-secreta")
    sin_hash = {k: v for k, v in p.items() if k != "clave_hash"}
    assert not pedidos.clave_valida(sin_hash, "clave-secreta")


def test_un_solo_cobro_activo_y_limite(aws):
    nuevo(aws)
    p = pedidos.reservar_cobro(aws, "1001", "pn", AHORA, 390, 2)
    assert p["estado"] == pedidos.COBRO_ENVIADO and p["cobros"] == 1
    with pytest.raises(pedidos.CobroNoPermitido) as e:
        pedidos.reservar_cobro(aws, "1001", "qr", AHORA + 10, 600, 2)
    assert e.value.codigo == "activo"
    # Ya venció: se permite reintentar aunque el mantenimiento no haya corrido
    pedidos.reservar_cobro(aws, "1001", "pn", AHORA + 391, 390, 2)
    with pytest.raises(pedidos.CobroNoPermitido) as e:
        pedidos.reservar_cobro(aws, "1001", "pn", AHORA + 800, 390, 2)
    assert e.value.codigo == "limite"


def test_reservar_pedido_inexistente(aws):
    with pytest.raises(pedidos.CobroNoPermitido) as e:
        pedidos.reservar_cobro(aws, "999", "pn", AHORA, 390, 5)
    assert e.value.codigo == "no_existe"


def test_marcar_vencidos(aws):
    nuevo(aws, "1")
    nuevo(aws, "2")
    pedidos.reservar_cobro(aws, "1", "pn", AHORA, 390, 5)
    pedidos.reservar_cobro(aws, "2", "pn", AHORA + 300, 390, 5)
    assert pedidos.marcar_vencidos(aws, AHORA + 400) == 1
    assert pedidos.obtener_pedido(aws, "1")["estado"] == pedidos.VENCIDO
    assert pedidos.obtener_pedido(aws, "2")["estado"] == pedidos.COBRO_ENVIADO
    v = pedidos.vista_publica(pedidos.obtener_pedido(aws, "1"), AHORA + 400, 5)
    assert v["estado"] == "vencido" and v["intentos_restantes"] == 4


def test_idempotencia_por_transaction_id(aws):
    nuevo(aws)
    pedidos.reservar_cobro(aws, "1001", "pn", AHORA, 390, 5)
    assert pedidos.registrar_pago(aws, "1001", pago(), AHORA + 5) == "nuevo"
    assert pedidos.registrar_pago(aws, "1001", pago(), AHORA + 6) == "duplicado"
    p = pedidos.obtener_pedido(aws, "1001")
    assert p["estado"] == pedidos.PAGADO_PENDIENTE_SHOPIFY and p["pago_tx"] == "01TX"
    assert "pagos_extra" not in p
    assert [x["numero"] for x in pedidos.pendientes_shopify(aws, AHORA + 10)] == ["1001"]


def test_segundo_pago_distinto_es_extra(aws):
    nuevo(aws)
    assert pedidos.registrar_pago(aws, "1001", pago("TX1"), AHORA) == "nuevo"
    assert pedidos.registrar_pago(aws, "1001", pago("TX2"), AHORA) == "extra"
    assert pedidos.registrar_pago(aws, "1001", pago("TX2"), AHORA) == "duplicado"
    assert pedidos.obtener_pedido(aws, "1001")["pagos_extra"] == 1


def test_pago_con_monto_distinto_va_a_revision(aws):
    nuevo(aws)
    assert pedidos.registrar_pago(aws, "1001", pago(monto="1.00"), AHORA) == "revisar"
    p = pedidos.obtener_pedido(aws, "1001")
    assert p["estado"] == pedidos.REVISAR_MONTO
    assert pedidos.pendientes_shopify(aws, AHORA + 10) == []


def test_pago_tardio_de_cobro_vencido_se_acepta(aws):
    nuevo(aws)
    pedidos.reservar_cobro(aws, "1001", "pn", AHORA, 390, 5)
    pedidos.marcar_vencidos(aws, AHORA + 400)
    assert pedidos.registrar_pago(aws, "1001", pago(), AHORA + 401) == "nuevo"


def test_pago_sin_pedido(aws):
    assert pedidos.registrar_pago(aws, None, pago(), AHORA) == "sin_pedido"
    assert pedidos.registrar_pago(aws, None, pago(), AHORA) == "duplicado"


def test_fallos_de_shopify_llegan_a_error_shopify(aws):
    nuevo(aws)
    pedidos.registrar_pago(aws, "1001", pago(), AHORA)
    for _ in range(3):
        pedidos.registrar_fallo_shopify(aws, "1001", AHORA, 3)
    p = pedidos.obtener_pedido(aws, "1001")
    assert p["estado"] == pedidos.ERROR_SHOPIFY
    v = pedidos.vista_publica(p, AHORA, 5)
    assert v["estado"] == "pagado" and v["en_tienda"] is False
    assert pedidos.pendientes_shopify(aws, AHORA + 10) == []


def test_vista_publica_solo_campos_permitidos(aws):
    nuevo(aws)
    v = pedidos.vista_publica(pedidos.obtener_pedido(aws, "1001"), AHORA, 5)
    assert v == {"pedido": "1001", "monto": "199.90", "moneda": "MXN", "estado": "pendiente",
                 "intentos_restantes": 5}
