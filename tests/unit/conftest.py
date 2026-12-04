"""Configuración común: AWS simulado con moto (nada real), secretos FALSOS."""
import base64
import os
import sys

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "..", "lambda"))

# Credenciales y región falsas: moto intercepta todas las llamadas.
os.environ.update({
    "AWS_ACCESS_KEY_ID": "testing", "AWS_SECRET_ACCESS_KEY": "testing",
    "AWS_SESSION_TOKEN": "testing", "AWS_DEFAULT_REGION": "us-east-2",
    "TABLE_NAME": "cobraya-pruebas", "SSM_PREFIX": "/cobraya",
    "COMERCIO_NOMBRE": "Tienda Prueba", "CODI_GATEWAY_NAME": "Pagar con CoDi",
    "MAX_COBROS_POR_PEDIDO": "3",
})

FAKE_PEY_SECRET = "whsec_" + base64.b64encode(b"secreto-falso-solo-para-pruebas!").decode()
FAKE_SHOPIFY_SECRET = "shpss_secreto_falso_de_pruebas"
PARAMS = {
    "/cobraya/pey-api-key": "pey_api_key_falsa",
    "/cobraya/pey-webhook-secret": FAKE_PEY_SECRET,
    "/cobraya/shopify-client-id": "client_id_falso",
    "/cobraya/shopify-client-secret": FAKE_SHOPIFY_SECRET,
    "/cobraya/shop-domain": "tienda-prueba.myshopify.com",
}


def crear_tabla(dynamodb):
    return dynamodb.create_table(
        TableName=os.environ["TABLE_NAME"],
        KeySchema=[{"AttributeName": "pk", "KeyType": "HASH"}],
        AttributeDefinitions=[
            {"AttributeName": "pk", "AttributeType": "S"},
            {"AttributeName": "gsi_estado", "AttributeType": "S"},
            {"AttributeName": "gsi_vence", "AttributeType": "N"},
        ],
        GlobalSecondaryIndexes=[{
            "IndexName": "PorEstado",
            "KeySchema": [{"AttributeName": "gsi_estado", "KeyType": "HASH"},
                          {"AttributeName": "gsi_vence", "KeyType": "RANGE"}],
            "Projection": {"ProjectionType": "ALL"},
        }],
        BillingMode="PAY_PER_REQUEST",
    )


@pytest.fixture
def aws():
    """DynamoDB + SSM simulados, con la tabla y los parámetros creados."""
    import boto3
    from moto import mock_aws

    import clientes
    import config
    import pedidos

    with mock_aws():
        tabla = crear_tabla(boto3.resource("dynamodb", region_name="us-east-2"))
        ssm = boto3.client("ssm", region_name="us-east-2")
        for nombre, valor in PARAMS.items():
            ssm.put_parameter(Name=nombre, Value=valor, Type="SecureString")
        config.limpiar_cache()
        pedidos.reiniciar()
        clientes._pey = clientes._shopify = clientes._shopify_firma = None
        yield tabla
        config.limpiar_cache()
        pedidos.reiniciar()
