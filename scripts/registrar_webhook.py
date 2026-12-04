"""Registra el webhook orders/create de Shopify apuntando a tu Lambda (se corre UNA vez).

Usa la mutación webhookSubscriptionCreate (topic ORDERS_CREATE) con un token del Admin API
obtenido por client credentials. Las credenciales se leen de SSM (/cobraya/...) con tus
credenciales de AWS: no tienes que pegarlas en la terminal.

Uso (PowerShell, desde la carpeta del proyecto):
    python scripts\\registrar_webhook.py https://xxxx.execute-api.us-east-2.amazonaws.com/prod/webhook/shopify
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "lambda"))

import boto3  # noqa: E402

from shopify_client import API_VERSION_DEFAULT, ShopifyClient, ShopifyError  # noqa: E402

REGION = "us-east-2"
PREFIJO = "/cobraya"


def main() -> int:
    if len(sys.argv) != 2 or not sys.argv[1].startswith("https://"):
        print("Uso: python scripts\\registrar_webhook.py <ShopifyWebhookUrl de cdk deploy>")
        return 2
    url = sys.argv[1]
    nombres = [f"{PREFIJO}/shop-domain", f"{PREFIJO}/shopify-client-id", f"{PREFIJO}/shopify-client-secret"]
    resp = boto3.client("ssm", region_name=REGION).get_parameters(Names=nombres, WithDecryption=True)
    if resp.get("InvalidParameters"):
        print("Faltan parámetros en SSM:", ", ".join(resp["InvalidParameters"]))
        return 1
    v = {p["Name"]: p["Value"].strip() for p in resp["Parameters"]}
    cliente = ShopifyClient(v[nombres[0]], v[nombres[1]], v[nombres[2]], api_version=API_VERSION_DEFAULT)
    try:
        sub = cliente.crear_webhook("ORDERS_CREATE", url)
    except ShopifyError as e:
        print("Shopify rechazó el registro:", e)
        print("Si dice que la dirección ya está en uso, el webhook ya estaba registrado: no hay nada que hacer.")
        return 1
    print("Webhook registrado:", sub.get("id"), sub.get("topic"), sub.get("uri"))
    return 0


if __name__ == "__main__":
    sys.exit(main())
