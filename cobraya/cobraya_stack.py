from aws_cdk import (
    CfnOutput,
    Duration,
    RemovalPolicy,
    Stack,
    aws_apigateway as apigw,
    aws_dynamodb as dynamodb,
    aws_events as events,
    aws_events_targets as targets,
    aws_lambda as _lambda,
    aws_logs as logs,
    aws_ssm as ssm,
)
from constructs import Construct

# Prefijo de los parámetros SSM (SecureString). Los creas TÚ a mano (ver README):
# CloudFormation no puede crear SecureString con valor, así que el stack solo los lee
# por nombre en tiempo de ejecución y les da permiso a las Lambdas.
SSM_PREFIX = "/cobraya"
PARAM_SHOPIFY_CLIENT_ID = "shopify-client-id"
PARAM_SHOPIFY_CLIENT_SECRET = "shopify-client-secret"
PARAM_SHOP_DOMAIN = "shop-domain"
PARAM_PEY_API_KEY = "pey-api-key"
PARAM_PEY_WEBHOOK_SECRET = "pey-webhook-secret"
PARAMS_SHOPIFY_API = [PARAM_SHOP_DOMAIN, PARAM_SHOPIFY_CLIENT_ID, PARAM_SHOPIFY_CLIENT_SECRET]

SHOPIFY_API_VERSION = "2026-10"  # versión estable más reciente (shopify.dev/docs/api/usage/versioning)


def _es_verdadero(valor, por_defecto: bool) -> bool:
    """El contexto llega como bool desde cdk.json o como texto desde -c clave=valor."""
    if valor is None:
        return por_defecto
    if isinstance(valor, bool):
        return valor
    return str(valor).strip().lower() not in ("false", "0", "no", "off", "")


CLAVE_TITULAR = "cobraya:titular_cuenta"


class TitularFaltante(Exception):
    """Falta cobraya:titular_cuenta: no se debe desplegar la página sin titular."""


def titular_obligatorio(app) -> str:
    """Titular de la cuenta para el despliegue real (app.py). Falla con un mensaje claro si falta.

    El valor vive en cdk.context.json (ignorado por git), no en cdk.json.
    """
    titular = " ".join(str(app.node.try_get_context(CLAVE_TITULAR) or "").split())
    if not titular:
        raise TitularFaltante(
            f'Falta el contexto "{CLAVE_TITULAR}". Agrégalo en cdk.context.json, por ejemplo: '
            f'{{"{CLAVE_TITULAR}": "NOMBRE COMO LO MUESTRA EL BANCO"}}, '
            f'o pásalo con -c {CLAVE_TITULAR}="...". No se despliega con el titular vacío.')
    return titular


class CobraYaStack(Stack):

    def __init__(self, scope: Construct, construct_id: str, **kwargs) -> None:
        super().__init__(scope, construct_id, **kwargs)

        comercio = self.node.try_get_context("cobraya:comercio_nombre") or "Mi Tienda"
        gateway = self.node.try_get_context("cobraya:codi_gateway_name") or "Pagar con CoDi"
        # Cobro push automático al celular del checkout (true por defecto).
        # Para apagarlo: "cobraya:cobro_automatico": false en cdk.json, o -c cobraya:cobro_automatico=false
        cobro_automatico = _es_verdadero(self.node.try_get_context("cobraya:cobro_automatico"), True)
        # Titular de la cuenta que recibe el dinero, como aparece en el banco del comprador.
        # Vive en cdk.context.json (no en git). app.py exige que exista (titular_obligatorio);
        # aquí sigue siendo opcional para poder sintetizar el stack en las pruebas.
        titular = str(self.node.try_get_context(CLAVE_TITULAR) or "").strip()

        # 1) Tabla única: pedidos, referencias de cobros e idempotencia de pagos.
        tabla = dynamodb.Table(
            self, "CobraYaTabla",
            partition_key=dynamodb.Attribute(name="pk", type=dynamodb.AttributeType.STRING),
            billing_mode=dynamodb.BillingMode.PAY_PER_REQUEST,
            time_to_live_attribute="ttl",
            # RETAIN: si se borra el stack (o se reemplaza la tabla), los pedidos y pagos se conservan.
            # Solo cambia DeletionPolicy/UpdateReplacePolicy; no reemplaza la tabla.
            removal_policy=RemovalPolicy.RETAIN,
        )
        # Índice disperso: solo pedidos con cobro activo o pendientes de marcar en Shopify.
        tabla.add_global_secondary_index(
            index_name="PorEstado",
            partition_key=dynamodb.Attribute(name="gsi_estado", type=dynamodb.AttributeType.STRING),
            sort_key=dynamodb.Attribute(name="gsi_vence", type=dynamodb.AttributeType.NUMBER),
        )

        entorno = {
            "TABLE_NAME": tabla.table_name,
            "SSM_PREFIX": SSM_PREFIX,
            "COMERCIO_NOMBRE": comercio,
            "CODI_GATEWAY_NAME": gateway,
            "SHOPIFY_API_VERSION": SHOPIFY_API_VERSION,
            "MAX_COBROS_POR_PEDIDO": "5",
            "VIGENCIA_QR": "600",
        }
        codigo = _lambda.Code.from_asset("lambda", exclude=["__pycache__", "*.pyc"])

        def funcion(id_: str, handler: str, timeout: int, params: list[str]) -> _lambda.Function:
            fn = _lambda.Function(
                self, id_,
                runtime=_lambda.Runtime.PYTHON_3_13,
                handler=handler,
                code=codigo,
                timeout=Duration.seconds(timeout),
                memory_size=256,
                environment=entorno,
                log_group=logs.LogGroup(
                    self, f"{id_}Logs",
                    retention=logs.RetentionDays.ONE_MONTH,
                    removal_policy=RemovalPolicy.DESTROY,
                ),
            )
            tabla.grant_read_write_data(fn)
            # Cada Lambda solo puede leer los parámetros que necesita.
            # (Cifrados con la llave aws/ssm por defecto: no hace falta permiso KMS extra.)
            for nombre in params:
                ssm.StringParameter.from_secure_string_parameter_attributes(
                    self, f"{id_}-{nombre}", parameter_name=f"{SSM_PREFIX}/{nombre}",
                ).grant_read(fn)
            return fn

        shopify_fn = funcion("ShopifyWebhookFn", "shopify_webhook.handler", 10,
                             [PARAM_SHOPIFY_CLIENT_SECRET])
        pagina_fn = funcion("PaginaPagoFn", "pagina.handler", 15, [PARAM_PEY_API_KEY])
        if titular:
            pagina_fn.add_environment("TITULAR_CUENTA", titular)
        pey_fn = funcion("PeyWebhookFn", "pey_webhook.handler", 20,
                         [PARAM_PEY_WEBHOOK_SECRET, *PARAMS_SHOPIFY_API])
        mant_fn = funcion("MantenimientoFn", "mantenimiento.handler", 60, PARAMS_SHOPIFY_API)

        if cobro_automatico:
            # Misma configuración que la página (cobro push a pey). Se invoca de forma
            # asíncrona y SIN reintentos: un reintento podría duplicar el aviso al cliente,
            # y si falla el cliente aún tiene la página /pagar del correo.
            cobro_fn = funcion("CobroAutoFn", "cobro_auto.handler", 15, [PARAM_PEY_API_KEY])
            cobro_fn.configure_async_invoke(retry_attempts=0, max_event_age=Duration.minutes(5))
            cobro_fn.grant_invoke(shopify_fn)  # lambda:InvokeFunction solo para ShopifyWebhookFn
            shopify_fn.add_environment("COBRO_AUTO_FN", cobro_fn.function_name)

        # 2) Tarea programada: vence cobros sin pagar y reintenta Shopify cada minuto.
        events.Rule(
            self, "MantenimientoCadaMinuto",
            schedule=events.Schedule.rate(Duration.minutes(1)),
            targets=[targets.LambdaFunction(mant_fn, retry_attempts=0)],
        )

        # 3) API Gateway. Límite general + límite más estricto para crear cobros.
        cobro_throttle = apigw.MethodDeploymentOptions(throttling_rate_limit=2, throttling_burst_limit=5)
        api = apigw.RestApi(
            self, "CobraYaApi",
            rest_api_name="cobraya-api",
            deploy_options=apigw.StageOptions(
                stage_name="prod",
                throttling_rate_limit=20,
                throttling_burst_limit=40,
                method_options={
                    "/api/pedido/{numero}/push/POST": cobro_throttle,
                    "/api/pedido/{numero}/qr/POST": cobro_throttle,
                },
            ),
        )
        pagina_int = apigw.LambdaIntegration(pagina_fn)
        api.root.add_method("GET", pagina_int)
        api.root.add_resource("pagar").add_method("GET", pagina_int)
        pedido = api.root.add_resource("api").add_resource("pedido").add_resource("{numero}")
        pedido.add_method("GET", pagina_int)
        pedido.add_resource("push").add_method("POST", pagina_int)
        pedido.add_resource("qr").add_method("POST", pagina_int)

        webhook = api.root.add_resource("webhook")
        webhook.add_resource("shopify").add_method("POST", apigw.LambdaIntegration(shopify_fn))
        webhook.add_resource("pey").add_method("POST", apigw.LambdaIntegration(pey_fn))

        CfnOutput(self, "PaginaPagoUrl", value=f"{api.url}pagar")
        CfnOutput(self, "ShopifyWebhookUrl", value=f"{api.url}webhook/shopify")
        CfnOutput(self, "PeyWebhookUrl", value=f"{api.url}webhook/pey")
        CfnOutput(self, "TableName", value=tabla.table_name)
