"""Concepto del cobro (lo que ve el comprador en su banco) y titular de la cuenta en la página."""
import json

import aws_cdk as core
import aws_cdk.assertions as assertions
import pytest

import cobros
from cobraya.cobraya_stack import CobraYaStack, TitularFaltante, titular_obligatorio
from tests.unit.test_flujo import ORDEN, api, evento_shopify, externos  # noqa: F401 (fixture)
import shopify_webhook


# ---- Concepto: "{comercio} #{numero}", máximo 19 caracteres ----

@pytest.mark.parametrize("comercio,numero,esperado", [
    ("Hilo Norte", "1008", "Hilo Norte #1008"),
    ("Hilo Norte", "1234567", "Hilo Norte #1234567"),              # justo 19
    ("Tienda Prueba", "1001", "Tienda Prueba #1001"),              # justo 19
    ("Tienda Prueba", "12345", "Tienda Prueb #12345"),             # se recorta el nombre
    ("La Tienda de la Esquina", "1008", "La Tienda de #1008"),     # sin espacio colgando
    ("Hilo Norte", "123456789012", "Hilo #123456789012"),          # número de 12 dígitos completo
    ("  Mi   Tienda  ", "1008", "Mi Tienda #1008"),                # espacios normalizados
    ("", "1008", "#1008"),
])
def test_concepto_formato_y_largo(monkeypatch, comercio, numero, esperado):
    monkeypatch.setenv("COMERCIO_NOMBRE", comercio)
    c = cobros.concepto(numero)
    assert c == esperado and len(c) <= cobros.LARGO_CONCEPTO_BANCO == 19
    assert c.endswith(f"#{numero}")  # el número nunca se recorta


@pytest.mark.parametrize("numero", ["1", "99", "1008", "1234567", "999999999999"])
def test_concepto_nunca_pasa_de_19_ni_corta_el_numero(monkeypatch, numero):
    monkeypatch.setenv("COMERCIO_NOMBRE", "Un Nombre De Comercio Larguísimo S.A. de C.V.")
    c = cobros.concepto(numero)
    assert len(c) <= 19 and c.endswith(" #" + numero)


def test_push_y_qr_mandan_el_mismo_concepto_a_pey(externos):
    shopify_webhook.handler(evento_shopify(ORDEN), None)
    assert api("POST", "/api/pedido/{numero}/push", "1001", {"telefono": "5512345678"})["statusCode"] == 200
    push = externos["pey"].peticiones[-1]["datos"]
    assert push["concept"] == "Tienda Prueba #1001" and push["numRef"] == "1001"
    # El QR (con otro pedido para no chocar con el cobro activo)
    shopify_webhook.handler(evento_shopify({**ORDEN, "order_number": 1002}), None)
    assert api("POST", "/api/pedido/{numero}/qr", "1002")["statusCode"] == 200
    qr = externos["pey"].peticiones[-1]["datos"]
    assert qr["concept"] == "Tienda Prueba #1002" and qr["numRef"] == "1002"


# ---- Titular de la cuenta en "Revisa tu celular" y QR ----

def test_titular_aparece_debajo_del_monto_en_push_y_qr(aws, monkeypatch):
    monkeypatch.setenv("TITULAR_CUENTA", "  TITULAR   DE PRUEBA SA ")
    cuerpo = api("GET", "/pagar")["body"]
    linea = '<p class="titular">En tu banco aparecerá como: TITULAR DE PRUEBA SA</p>'
    assert cuerpo.count(linea) == 2 and "{{TITULAR}}" not in cuerpo
    for seccion, fin in (('<section id="vEsperando"', '<ol class="pasos">'),
                         ('<section id="vQr"', '<div class="espera"')):
        i = cuerpo.index(seccion)
        bloque = cuerpo[i:cuerpo.index(fin, i)]
        assert bloque.index('<p class="monto">') < bloque.index(linea)  # debajo del monto
    # Texto apagado
    assert ".titular { color:var(--apagado);" in cuerpo
    # Solo en esas dos pantallas
    for otra in ('<section id="cobrar"', '<section id="pagado"', '<section id="vVencido"'):
        i = cuerpo.index(otra)
        assert linea not in cuerpo[i:cuerpo.index("</section>", i)]


def test_titular_se_escapa(aws, monkeypatch):
    monkeypatch.setenv("TITULAR_CUENTA", '<b>X</b> & "Y"')
    cuerpo = api("GET", "/pagar")["body"]
    assert "En tu banco aparecerá como: &lt;b&gt;X&lt;/b&gt; &amp; &quot;Y&quot;</p>" in cuerpo
    assert "<b>X</b>" not in cuerpo


@pytest.mark.parametrize("valor", [None, "", "   "])
def test_sin_titular_no_se_muestra_nada(aws, monkeypatch, valor):
    if valor is None:
        monkeypatch.delenv("TITULAR_CUENTA", raising=False)
    else:
        monkeypatch.setenv("TITULAR_CUENTA", valor)
    cuerpo = api("GET", "/pagar")["body"]
    assert "En tu banco aparecerá como" not in cuerpo and 'class="titular"' not in cuerpo
    assert "{{TITULAR}}" not in cuerpo


def _funciones(contexto: dict) -> dict:
    t = assertions.Template.from_stack(CobraYaStack(core.App(context=contexto), "cobraya-titular"))
    return {k: v["Properties"]["Environment"]["Variables"]
            for k, v in t.find_resources("AWS::Lambda::Function").items()}


def test_stack_titular_solo_en_la_pagina():
    fns = _funciones({"cobraya:titular_cuenta": "TITULAR DE PRUEBA SA"})
    [pagina] = [v for k, v in fns.items() if k.startswith("PaginaPagoFn")]
    assert pagina["TITULAR_CUENTA"] == "TITULAR DE PRUEBA SA"
    otras = [v for k, v in fns.items() if not k.startswith("PaginaPagoFn")]
    assert len(otras) == 4 and all("TITULAR_CUENTA" not in v for v in otras)


@pytest.mark.parametrize("contexto", [{}, {"cobraya:titular_cuenta": ""}, {"cobraya:titular_cuenta": "  "}])
def test_stack_sin_titular_no_agrega_variable(contexto):
    assert all("TITULAR_CUENTA" not in v for v in _funciones(contexto).values())


def test_cdk_json_no_tiene_el_titular():
    """El titular vive en cdk.context.json (ignorado por git), no en cdk.json."""
    with open("cdk.json", encoding="utf-8") as f:
        ctx = json.load(f)["context"]
    assert "cobraya:titular_cuenta" not in ctx
    assert ctx["cobraya:comercio_nombre"] == "Hilo Norte" and ctx["cobraya:cobro_automatico"] is True


def test_cdk_context_json_esta_ignorado():
    with open(".gitignore", encoding="utf-8") as f:
        assert "cdk.context.json" in [l.strip() for l in f]


@pytest.mark.parametrize("contexto", [{}, {"cobraya:titular_cuenta": ""}, {"cobraya:titular_cuenta": "   "}])
def test_titular_obligatorio_falla_con_mensaje_claro(contexto):
    with pytest.raises(TitularFaltante, match="cobraya:titular_cuenta"):
        titular_obligatorio(core.App(context=contexto))


def test_titular_obligatorio_devuelve_el_valor_normalizado():
    assert titular_obligatorio(core.App(context={"cobraya:titular_cuenta": "  TITULAR   DE PRUEBA "}))         == "TITULAR DE PRUEBA"
