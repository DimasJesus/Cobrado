"""Caché de parámetros SSM y plantilla del stack de CDK."""
import aws_cdk as core
import aws_cdk.assertions as assertions
import boto3
import pytest

import config
from cobraya.cobraya_stack import CobraYaStack


def test_ssm_cache_5_minutos(aws, monkeypatch):
    llamadas = []
    real = config._cliente_ssm()
    original = real.get_parameters

    def contar(**kw):
        llamadas.append(kw["Names"])
        return original(**kw)

    monkeypatch.setattr(real, "get_parameters", contar)
    reloj = {"t": 1000.0}
    monkeypatch.setattr(config, "_clock", lambda: reloj["t"])
    assert config.obtener("pey-api-key") == {"pey-api-key": "pey_api_key_falsa"}
    reloj["t"] += 299
    config.obtener("pey-api-key")
    assert len(llamadas) == 1
    reloj["t"] += 1
    config.obtener("pey-api-key")
    assert len(llamadas) == 2


def test_ssm_parametro_faltante(aws):
    boto3.client("ssm", region_name="us-east-2").delete_parameter(Name="/cobraya/pey-api-key")
    with pytest.raises(config.ConfigError) as e:
        config.obtener("pey-api-key")
    assert "/cobraya/pey-api-key" in str(e.value)


@pytest.fixture(scope="module")
def template():
    app = core.App()
    return assertions.Template.from_stack(CobraYaStack(app, "cobraya-pruebas"))


def test_recursos_del_stack(template):
    template.resource_count_is("AWS::DynamoDB::Table", 1)
    template.resource_count_is("AWS::Lambda::Function", 5)  # + CobroAutoFn
    template.has_resource_properties("AWS::Lambda::Function", {"Runtime": "python3.13"})
    template.has_resource_properties("AWS::DynamoDB::Table", {
        "TimeToLiveSpecification": {"AttributeName": "ttl", "Enabled": True},
        "GlobalSecondaryIndexes": assertions.Match.array_with([
            assertions.Match.object_like({"IndexName": "PorEstado"})]),
    })
    template.has_resource_properties("AWS::Events::Rule", {"ScheduleExpression": "rate(1 minute)"})
    template.has_resource_properties("AWS::Lambda::Function", {
        "Environment": {"Variables": assertions.Match.object_like({
            "SSM_PREFIX": "/cobraya", "SHOPIFY_API_VERSION": "2026-10",
            "CODI_GATEWAY_NAME": "Pagar con CoDi"})},
    })


def test_tabla_se_conserva_y_mantiene_su_id_logico(template):
    tablas = template.find_resources("AWS::DynamoDB::Table")
    [(id_logico, tabla)] = tablas.items()
    assert id_logico.startswith("CobraYaTabla")  # mismo id lógico: no se reemplaza la tabla
    assert tabla["DeletionPolicy"] == "Retain" and tabla["UpdateReplacePolicy"] == "Retain"


def test_rutas_de_la_api(template):
    rutas = {r["Properties"]["PathPart"]
             for r in template.find_resources("AWS::ApiGateway::Resource").values()}
    assert {"pagar", "api", "pedido", "{numero}", "push", "qr", "webhook", "shopify", "pey"} <= rutas
    template.resource_count_is("AWS::ApiGateway::Method", 7)


def test_permisos_ssm_por_lambda(template):
    """Cada parámetro /cobraya/... se lee con ssm:GetParameters; nada fuera de /cobraya."""
    texto = str(template.to_json())
    for nombre in ("shopify-client-id", "shopify-client-secret", "shop-domain",
                   "pey-api-key", "pey-webhook-secret"):
        assert f"parameter/cobraya/{nombre}" in texto
    assert "pey-hackaton" not in texto
    template.has_resource_properties("AWS::IAM::Policy", {
        "PolicyDocument": {"Statement": assertions.Match.array_with([
            assertions.Match.object_like({
                "Action": assertions.Match.array_with(["ssm:GetParameters"]),
            }),
        ])},
    })
