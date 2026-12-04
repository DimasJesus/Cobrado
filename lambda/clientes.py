"""Crea (y reutiliza mientras la Lambda siga caliente) los clientes de pey y Shopify,
con credenciales leídas de SSM. También la sincronización de un pago con Shopify."""
import os

import config
import pedidos
from http_utils import log
from pey_client import PeyClient
from shopify_client import API_VERSION_DEFAULT, ShopifyClient, ShopifyError

MAX_INTENTOS_SHOPIFY = int(os.environ.get("MAX_INTENTOS_SHOPIFY", "60"))
_pey = None
_shopify = None
_shopify_firma = None


def pey() -> PeyClient:
    global _pey
    api_key = config.obtener("pey-api-key")["pey-api-key"]
    if _pey is None or _pey._api_key != api_key:
        _pey = PeyClient(api_key)
    return _pey


def shopify() -> ShopifyClient:
    """El token (~24 h) queda en memoria dentro del cliente; no se guarda en ningún lado."""
    global _shopify, _shopify_firma
    c = config.obtener("shop-domain", "shopify-client-id", "shopify-client-secret")
    firma = (c["shop-domain"], c["shopify-client-id"], c["shopify-client-secret"])
    if _shopify is None or _shopify_firma != firma:
        _shopify = ShopifyClient(*firma, api_version=os.environ.get("SHOPIFY_API_VERSION",
                                                                    API_VERSION_DEFAULT))
        _shopify_firma = firma
    return _shopify


def sincronizar_con_shopify(t, pedido: dict, ahora: int) -> bool:
    """orderMarkAsPaid para un pedido cobrado. Si falla, queda pagado_pendiente_shopify
    y la Lambda de mantenimiento lo reintenta cada minuto."""
    numero = pedido["numero"]
    try:
        shopify().marcar_pagado(pedido["shopify_gid"])
    except (ShopifyError, config.ConfigError) as e:
        intentos = pedidos.registrar_fallo_shopify(t, numero, ahora, MAX_INTENTOS_SHOPIFY)
        log(msg="shopify falló", pedido=numero, intentos=intentos, error=str(e))
        return False
    pedidos.marcar_sincronizado(t, numero, ahora)
    log(msg="pedido marcado pagado en shopify", pedido=numero)
    return True
