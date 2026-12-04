"""Cobro automático: webhook orders/create -> CobroAutoFn (asíncrona) -> cobro push de pey.

AWS simulado con moto; la invocación de Lambda se reemplaza por un cliente falso que
guarda cada llamada (y luego se la pasamos a cobro_auto.handler como haría AWS).
"""
import json

import aws_cdk as core
import aws_cdk.assertions as assertions
import pytest

import cobro_auto
import pedidos
import pey_client
import shopify_client
import shopify_webhook
from cobraya.cobraya_stack import CobraYaStack
from tests.unit.fakes import FakeOpener, http_error
from tests.unit.test_flujo import ORDEN, api, evento_shopify, externos  # noqa: F401 (fixture)

TEL = "5598765432"
FN = "CobraYaStack-CobroAutoFn-falsa"


def _sin_telefonos(orden: dict) -> dict:
    o = {k: v for k, v in orden.items() if k not in ("phone", "billing_address", "shipping_address")}
    o["customer"] = {k: v for k, v in (orden.get("customer") or {}).items() if k != "phone"}
    return o


def con_telefono(campo: str, valor) -> dict:
    o = _sin_telefonos(ORDEN)
    if campo == "phone":
        o["phone"] = valor
    elif campo == "customer":
        o["customer"]["phone"] = valor
    else:
        o[campo] = {"address1": "Calle Secreta 1", "phone": valor}
    return o


def trozos(texto: str, n: int = 6):
    return {texto[i:i + n] for i in range(len(texto) - n + 1)}


class FakeLambda:
    def __init__(self, error: Exception | None = None):
        self.invocaciones = []
        self.error = error

    def invoke(self, **kw):
        if self.error:
            raise self.error
        self.invocaciones.append({**kw, "evento": json.loads(kw["Payload"])})
        return {"StatusCode": 202}


@pytest.fixture
def auto(externos, monkeypatch):
    fake = FakeLambda()
    monkeypatch.setenv("COBRO_AUTO_FN", FN)
    monkeypatch.setattr(shopify_webhook, "_cliente_lambda", lambda: fake)
    return {**externos, "lambda": fake}


def webhook(orden):
    return shopify_webhook.handler(evento_shopify(orden), None)


def ejecutar_invocaciones(fake: FakeLambda):
    """Lo que haría AWS con cada invocación asíncrona."""
    return [cobro_auto.handler(i["evento"], None) for i in fake.invocaciones]


# ---- Normalización del teléfono ----

@pytest.mark.parametrize("entrada", [
    "5598765432", "55 9876 5432", "55-9876-5432", "(55) 9876-5432", " 55.9876.5432 ",
    "+52 55 9876 5432", "+525598765432", "52 5598765432", "+52-55-9876-5432",
    "+521 55 9876 5432", "5215598765432", "+52 1 55 9876 5432", 5598765432,
])
def test_normalizar_telefono_valido(entrada):
    assert pey_client.normalizar_telefono(entrada) == TEL


@pytest.mark.parametrize("entrada", [
    None, "", "   ", "123", "559876543", "55987654321", "+1 555 987 6543", "15598765432",
    "535598765432",        # 12 dígitos que no empiezan con 52
    "5225598765432",       # 13 dígitos que no empiezan con 521
    "abc", True, 12.5, ["5598765432"], {"phone": "5598765432"},
])
def test_normalizar_telefono_invalido(entrada):
    assert pey_client.normalizar_telefono(entrada) is None


# ---- De dónde sale el teléfono ----

@pytest.mark.parametrize("campo", ["billing_address", "phone", "customer", "shipping_address"])
def test_telefono_en_cada_campo_invoca_cobro(auto, campo):
    r = webhook(con_telefono(campo, "+52 55 9876 5432"))
    assert r["statusCode"] == 200 and json.loads(r["body"]) == {"ok": True}
    [inv] = auto["lambda"].invocaciones
    assert inv["FunctionName"] == FN and inv["InvocationType"] == "Event"
    assert inv["evento"] == {"numero": "1001", "telefono": TEL}
    assert auto["pey"].peticiones == []  # el webhook NUNCA llama a pey


def test_orden_de_prioridad_de_los_campos():
    o = _sin_telefonos(ORDEN)
    o["billing_address"] = {"phone": "5511111111"}
    o["phone"] = "5522222222"
    o["customer"]["phone"] = "5533333333"
    o["shipping_address"] = {"phone": "5544444444"}
    assert shopify_client.telefono_desde_webhook(o) == "5511111111"
    del o["billing_address"]
    assert shopify_client.telefono_desde_webhook(o) == "5522222222"
    del o["phone"]
    assert shopify_client.telefono_desde_webhook(o) == "5533333333"
    o["customer"] = None
    assert shopify_client.telefono_desde_webhook(o) == "5544444444"
    o["shipping_address"] = "no es un dict"
    assert shopify_client.telefono_desde_webhook(o) is None


def test_si_el_primero_es_invalido_usa_el_siguiente_valido():
    o = _sin_telefonos(ORDEN)
    o["billing_address"] = {"phone": "123"}
    o["shipping_address"] = {"phone": "55-9876-5432"}
    assert shopify_client.telefono_desde_webhook(o) == TEL


@pytest.mark.parametrize("valor", ["55 9876 5432", "55-9876-5432", "+521 55 9876 5432", "5598765432"])
def test_formatos_llegan_normalizados_a_la_invocacion(auto, valor):
    webhook(con_telefono("billing_address", valor))
    assert auto["lambda"].invocaciones[0]["evento"]["telefono"] == TEL


@pytest.mark.parametrize("orden", [
    _sin_telefonos(ORDEN),
    con_telefono("billing_address", None),
    con_telefono("phone", ""),
    con_telefono("customer", "123"),
    con_telefono("shipping_address", "+1 555 987 6543"),
], ids=["sin_telefono", "null", "vacio", "corto", "extranjero"])
def test_sin_telefono_valido_no_invoca_y_guarda_el_pedido(auto, capsys, orden):
    r = webhook(orden)
    assert r["statusCode"] == 200
    assert auto["lambda"].invocaciones == []
    assert pedidos.obtener_pedido(auto["tabla"], "1001")["estado"] == "pendiente"
    lineas = [json.loads(x) for x in capsys.readouterr().out.splitlines()]
    omitido = [x for x in lineas if x["msg"] == "cobro automático omitido"]
    assert omitido == [{"msg": "cobro automático omitido", "motivo": "sin teléfono válido", "pedido": "1001"}]


# ---- Reintentos, otros pedidos y fallas ----

def test_reintento_del_webhook_no_invoca_dos_veces(auto):
    orden = con_telefono("billing_address", TEL)
    assert webhook(orden)["statusCode"] == 200
    assert webhook(orden)["statusCode"] == 200
    assert webhook(orden)["statusCode"] == 200
    assert len(auto["lambda"].invocaciones) == 1


def test_pedido_no_codi_o_pagado_no_invoca(auto):
    webhook({**con_telefono("phone", TEL), "payment_gateway_names": ["shopify_payments"]})
    webhook({**con_telefono("phone", TEL), "financial_status": "paid"})
    webhook({**con_telefono("phone", TEL), "currency": "USD"})
    assert auto["lambda"].invocaciones == []


def test_sin_variable_de_entorno_no_invoca(auto, monkeypatch):
    monkeypatch.delenv("COBRO_AUTO_FN")
    assert webhook(con_telefono("phone", TEL))["statusCode"] == 200
    assert auto["lambda"].invocaciones == []
    assert pedidos.obtener_pedido(auto["tabla"], "1001") is not None


def test_si_la_invocacion_falla_el_webhook_responde_200(auto, capsys):
    auto["lambda"].error = RuntimeError(f"no se pudo invocar con {TEL}")
    r = webhook(con_telefono("phone", TEL))
    assert r["statusCode"] == 200
    assert pedidos.obtener_pedido(auto["tabla"], "1001")["estado"] == "pendiente"
    salida = capsys.readouterr().out
    assert "cobro automático no se pudo invocar" in salida
    assert not any(t in salida for t in trozos(TEL))


# ---- CobroAutoFn ----

def test_flujo_completo_cobro_automatico(auto):
    webhook(con_telefono("billing_address", "+52 1 55 9876 5432"))
    assert ejecutar_invocaciones(auto["lambda"]) == [{"ok": True, "resultado": "enviado"}]
    [push] = auto["pey"].peticiones
    assert push["url"].endswith("/codi/pn")
    d = push["datos"]
    assert d["phoneNumber"] == TEL and d["amount"] == 0.01 and d["expiration"] == 360
    assert d["metadata"] == {"pedido": "1001", "origen": "cobraya"}
    p = pedidos.obtener_pedido(auto["tabla"], "1001")
    assert p["estado"] == "cobro_enviado" and p["cobro_tipo"] == "pn" and p["cobros"] == 1
    # La página (respaldo) ya ve el cobro activo y no deja mandar otro
    v = json.loads(api("GET", "/api/pedido/{numero}", "1001")["body"])
    assert v["estado"] == "esperando" and v["cobro_tipo"] == "pn"
    assert api("POST", "/api/pedido/{numero}/push", "1001", {"telefono": TEL})["statusCode"] == 409


def test_cobro_auto_con_pedido_pagado_no_cobra(auto):
    webhook(con_telefono("phone", TEL))
    auto["tabla"].update_item(Key={"pk": "PEDIDO#1001"}, UpdateExpression="SET estado = :p",
                              ExpressionAttributeValues={":p": pedidos.PAGADO})
    assert ejecutar_invocaciones(auto["lambda"]) == [{"ok": False, "resultado": "pagado"}]
    assert auto["pey"].peticiones == []
    assert pedidos.obtener_pedido(auto["tabla"], "1001")["cobros"] == 0


def test_cobro_auto_con_cobro_activo_no_cobra(auto):
    webhook(con_telefono("phone", TEL))
    # El cliente abrió la página y pidió un QR antes de que corriera CobroAutoFn
    assert api("POST", "/api/pedido/{numero}/qr", "1001")["statusCode"] == 200
    assert ejecutar_invocaciones(auto["lambda"]) == [{"ok": False, "resultado": "activo"}]
    assert [p["url"].rsplit("/", 1)[-1] for p in auto["pey"].peticiones] == ["qr"]
    assert pedidos.obtener_pedido(auto["tabla"], "1001")["cobros"] == 1


def test_cobro_auto_respeta_el_limite(auto, monkeypatch):
    monkeypatch.setenv("MAX_COBROS_POR_PEDIDO", "0")
    webhook(con_telefono("phone", TEL))
    assert ejecutar_invocaciones(auto["lambda"]) == [{"ok": False, "resultado": "limite"}]
    assert auto["pey"].peticiones == []


def test_cobro_auto_pedido_inexistente_o_datos_invalidos(auto):
    assert cobro_auto.handler({"numero": "999", "telefono": TEL}, None)["resultado"] == "no_existe"
    for ev in ({}, None, {"numero": "1001"}, {"numero": "abc", "telefono": TEL},
               {"numero": "1001", "telefono": "123"}):
        assert cobro_auto.handler(ev, None) == {"ok": False, "resultado": "datos_invalidos"}
    assert auto["pey"].peticiones == []


def test_cobro_auto_si_pey_falla_libera_y_la_pagina_sirve_de_respaldo(auto, monkeypatch):
    webhook(con_telefono("phone", TEL))
    op = FakeOpener(lambda p: http_error(p["url"], 400, {"error": {"type": "INVALID_PARAMETER"}}))
    monkeypatch.setattr(cobro_auto.cobros.clientes, "pey", lambda: pey_client.PeyClient("k", opener=op))
    assert ejecutar_invocaciones(auto["lambda"]) == [{"ok": False, "resultado": "pey_fallo"}]
    v = json.loads(api("GET", "/api/pedido/{numero}", "1001")["body"])
    assert v["estado"] == "pendiente" and "celular" in v["mensaje"] and v["intentos_restantes"] == 2
    # Reintento desde la página con otro número (pey vuelve a responder bien)
    monkeypatch.setattr(cobro_auto.cobros.clientes, "pey",
                        lambda: pey_client.PeyClient("k", opener=auto["pey"]))
    assert api("POST", "/api/pedido/{numero}/push", "1001", {"telefono": "5511112222"})["statusCode"] == 200


# ---- Privacidad del teléfono ----

def test_telefono_nunca_en_dynamodb_ni_en_logs(auto, capsys):
    webhook(con_telefono("billing_address", "+52 1 55 9876 5432"))
    webhook(con_telefono("billing_address", "+52 1 55 9876 5432"))  # reintento
    ejecutar_invocaciones(auto["lambda"])
    assert auto["pey"].peticiones[0]["datos"]["phoneNumber"] == TEL  # sí llegó a pey
    todo = json.dumps(auto["tabla"].scan()["Items"], default=str)
    salida = capsys.readouterr().out
    assert "cobro automático solicitado" in salida and "cobro enviado" in salida
    for trozo in trozos(TEL) | {"+52 1 55 9876 5432"}:
        assert trozo not in todo, f"teléfono en DynamoDB: {trozo}"
        assert trozo not in salida, f"teléfono en logs: {trozo}"


def test_telefono_no_se_loguea_si_pey_falla(auto, monkeypatch, capsys):
    webhook(con_telefono("phone", TEL))
    op = FakeOpener(lambda p: http_error(p["url"], 400, {"error": {
        "type": "INVALID_PARAMETER", "message": "bad phone", "requestId": "req1"}}))
    monkeypatch.setattr(cobro_auto.cobros.clientes, "pey", lambda: pey_client.PeyClient("k", opener=op))
    ejecutar_invocaciones(auto["lambda"])
    salida = capsys.readouterr().out
    assert "cobro rechazado" in salida and '"origen": "automatico"' in salida
    assert not any(t in salida for t in trozos(TEL))
    assert not any(t in json.dumps(auto["tabla"].scan()["Items"], default=str) for t in trozos(TEL))


# ---- CDK ----

def _plantilla(contexto: dict | None = None):
    app = core.App(context=contexto or {})
    return assertions.Template.from_stack(CobraYaStack(app, "cobraya-auto"))


def _funcion(template, prefijo: str) -> tuple[str, dict]:
    [(lid, rec)] = [(k, v) for k, v in template.find_resources("AWS::Lambda::Function").items()
                    if k.startswith(prefijo)]
    return lid, rec


def test_stack_cobro_auto_activado_por_defecto():
    t = _plantilla()
    t.resource_count_is("AWS::Lambda::Function", 5)
    auto_id, auto_fn = _funcion(t, "CobroAutoFn")
    pagina_id, pagina_fn = _funcion(t, "PaginaPagoFn")
    shop_id, shop_fn = _funcion(t, "ShopifyWebhookFn")
    a, p = auto_fn["Properties"], pagina_fn["Properties"]
    assert a["Handler"] == "cobro_auto.handler"
    assert a["Runtime"] == p["Runtime"] == "python3.13"
    assert a["Timeout"] == p["Timeout"] and a["MemorySize"] == p["MemorySize"]
    assert a["Environment"] == p["Environment"]
    # Solo la Lambda del webhook recibe el nombre de CobroAutoFn
    assert shop_fn["Properties"]["Environment"]["Variables"]["COBRO_AUTO_FN"] == {"Ref": auto_id}
    for lid, rec in t.find_resources("AWS::Lambda::Function").items():
        if lid != shop_id:
            assert "COBRO_AUTO_FN" not in rec["Properties"]["Environment"]["Variables"]
    # Sin reintentos asíncronos
    t.has_resource_properties("AWS::Lambda::EventInvokeConfig", {
        "FunctionName": {"Ref": auto_id}, "MaximumRetryAttempts": 0})

    # lambda:InvokeFunction sobre CobroAutoFn: solo en el rol de ShopifyWebhookFn
    rol_shop = shop_fn["Properties"]["Role"]["Fn::GetAtt"][0]
    rol_auto = a["Role"]["Fn::GetAtt"][0]
    rol_pagina = p["Role"]["Fn::GetAtt"][0]
    con_invoke = set()
    for pol in t.find_resources("AWS::IAM::Policy").values():
        texto = json.dumps(pol["Properties"]["PolicyDocument"])
        if "lambda:InvokeFunction" in texto:
            assert auto_id in texto
            for rol in pol["Properties"]["Roles"]:
                con_invoke.add(rol["Ref"])
        if rol_auto in [r["Ref"] for r in pol["Properties"]["Roles"]]:
            # misma tabla y mismo parámetro SSM que la página
            assert "dynamodb:PutItem" in texto and "parameter/cobraya/pey-api-key" in texto
            assert "pey-webhook-secret" not in texto and "shopify-client-secret" not in texto
    assert con_invoke == {rol_shop}
    assert rol_pagina not in con_invoke


@pytest.mark.parametrize("valor", [False, "false", "False", "0"])
def test_stack_cobro_auto_se_puede_apagar(valor):
    t = _plantilla({"cobraya:cobro_automatico": valor})
    t.resource_count_is("AWS::Lambda::Function", 4)
    for lid, rec in t.find_resources("AWS::Lambda::Function").items():
        assert "COBRO_AUTO_FN" not in rec["Properties"]["Environment"]["Variables"]
        assert not lid.startswith("CobroAutoFn")
    for pol in t.find_resources("AWS::IAM::Policy").values():
        assert "lambda:InvokeFunction" not in json.dumps(pol)
