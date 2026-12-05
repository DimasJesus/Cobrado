# Cobrado: cobros CoDi para pedidos de Shopify (con pey)

> **Nombre interno:** el producto se llama **Cobrado**, pero el código, el stack (`CobraYaStack`), las
> Lambdas, los parámetros de SSM (`/cobraya/...`), la tabla, las variables de contexto (`cobraya:...`) y la
> carpeta siguen llamándose **CobraYa**. No los renombres: cambiarlos crearía recursos nuevos en AWS.

Cobrado deja que tus clientes de Shopify paguen con **CoDi** (Banco de México) usando la API de
[pey](https://docs.pey.mx). El cliente compra con el método de pago manual **"Pagar con CoDi"** y
**en cuanto se crea el pedido le llega la solicitud de cobro a su app bancaria**, al celular que escribió en
el checkout (cobro automático; no tiene que abrir ninguna página). Cuando paga, el pedido se marca como
pagado en Shopify automáticamente. La página `/pagar` (botón del correo de confirmación) queda como
**respaldo**: para reintentar el cobro con otro número, si el automático no llegó o venció, o para pagar con
**QR** desde la computadora.

Todo corre en AWS (región **us-east-2, Ohio**) con AWS CDK en Python: API Gateway + Lambda
(Python 3.13) + DynamoDB + una regla programada de EventBridge.

> Este repositorio y su stack (`CobraYaStack`) son **independientes** del proyecto
> `pey-hackaton` (`PeyHackatonStack`). Sus parámetros viven en `/cobraya/...` y no comparten nada.

---

## 1. Cómo funciona (arquitectura breve)

```
Shopify (pedido con "Pagar con CoDi")
   │  webhook orders/create (firmado con HMAC)
   ▼
POST /webhook/shopify ──► Lambda ShopifyWebhookFn ──► DynamoDB: pedido "pendiente"
                               │ solo si el pedido es NUEVO y trae celular válido:
                               │ lambda invoke asíncrono (Event) {numero, telefono}; responde 200 ya
                               ▼
                         Lambda CobroAutoFn ──► pey POST /codi/pn (cobro automático al celular)
                         (misma lógica que /push)                ▲
Cliente en el celular (respaldo: botón del correo)       │
GET  /pagar  (página HTML)                               │
GET  /api/pedido/{n}         (la página pregunta c/3 s) ─┤
POST /api/pedido/{n}/push    ──► Lambda PaginaPagoFn ──► pey POST /codi/pn  (cobro al celular)
POST /api/pedido/{n}/qr      ──►                      ──► pey POST /codi/qr  (QR con vigencia)
                                                         │
pey (aviso de pago, firmado Standard Webhooks)           │
POST /webhook/pey ──► Lambda PeyWebhookFn ──► DynamoDB: "pagado" (una sola vez por transactionId)
                                         └──► Shopify GraphQL orderMarkAsPaid
EventBridge cada 1 min ──► Lambda MantenimientoFn:
   • marca "vencido" los cobros sin pagar (pey no avisa vencimientos) → el cliente puede reintentar
   • reintenta orderMarkAsPaid de pedidos en "pagado_pendiente_shopify"
```

Estados de un pedido: `pendiente` → `cobro_enviado` → (`vencido` → reintento) → `pagado_pendiente_shopify` → `pagado`.
Casos raros: `revisar_monto` (llegó un pago con monto distinto) y `error_shopify` (Shopify falló 60 veces seguidas;
el cliente ya pagó, márcalo a mano en Shopify).

### Archivos

| Archivo | Qué hace |
|---|---|
| `app.py` | Crea el stack `CobraYaStack` en us-east-2 |
| `cobraya/cobraya_stack.py` | Infraestructura (tabla, 5 Lambdas, API, regla programada, permisos) |
| `lambda/pey_client.py` | **Todo lo de pey** (cobro push, QR, lectura de avisos). Para cambiar de proveedor, cambia este archivo |
| `lambda/shopify_client.py` | **Todo lo de Shopify** (HMAC del webhook, token, `orderMarkAsPaid`, registro de webhook) |
| `lambda/signature.py` | Verificación de firmas Standard Webhooks de pey (igual que en pey-hackaton) |
| `lambda/pedidos.py` | DynamoDB: pedidos, límites de cobros, idempotencia, vencimientos |
| `lambda/cobros.py` | Lógica **única** para crear un cobro (reserva, límite, un cobro activo, monto guardado, liberar si falla). La usan la página y el cobro automático |
| `lambda/shopify_webhook.py`, `cobro_auto.py`, `pey_webhook.py`, `pagina.py`, `mantenimiento.py` | Las 5 Lambdas |
| `lambda/pagina.html` | La página de pago (HTML + JS sin frameworks) |
| `scripts/registrar_webhook.py` | Registra el webhook `orders/create` en Shopify (se corre una vez) |
| `tests/unit/` | Pruebas (AWS, pey y Shopify simulados; no se usa nada real) |

### Seguridad y reglas que ya cumple

- **El monto sale del pedido guardado** (el total que mandó Shopify), nunca del navegador.
- **Saber el número de pedido no basta.** La página y su API exigen la clave `k`, que es el **token del
  pedido** de Shopify (campo `token` del webhook `orders/create`, 32 caracteres; llega solo en el botón del
  correo de confirmación). En DynamoDB se guarda únicamente su SHA-256 (`clave_hash`) y se compara en tiempo
  constante. Sin `k` o con `k` incorrecta la API responde la misma 404 que para un pedido inexistente. El
  token nunca se guarda ni se loguea en claro. Si un webhook `orders/create` no trae `token`, el pedido se
  ignora (log con motivo `sin token`).
- **Máximo 5 cobros por pedido** (push + QR) y **solo un cobro activo a la vez**; además, API Gateway limita
  la creación de cobros (2 por segundo, ráfaga de 5).
- El QR **siempre tiene vigencia** (10 min). Con vigencia 0 un QR de pey no vence y se puede pagar varias veces.
- **Webhooks verificados:** Shopify (HMAC-SHA256 con el client secret) y pey (Standard Webhooks, tolerancia 300 s).
  Si la firma falla responden 401 y no hacen nada.
- **Idempotencia:** cada `transactionId` de pey se procesa una sola vez (escritura condicional en DynamoDB).
  Si llega un segundo pago para un pedido ya pagado, se registra como `pagos_extra` para que lo devuelvas.
- **Datos personales:** no se guarda nombre, correo, teléfono ni datos bancarios del pagador
  (la metadata de los avisos de pey trae CLABE y clave de rastreo: no se guarda ni se loguea).
  La página muestra solo número de pedido, monto, estado y QR.
- **Teléfono del cobro automático:** se lee del webhook `orders/create` (en este orden:
  `billing_address.phone`, `phone`, `customer.phone`, `shipping_address.phone`; se usa el primero válido),
  se normaliza (solo dígitos; `+52 …` y `+521 …` → 10 dígitos) y se valida. Solo viaja en memoria:
  webhook → invocación asíncrona de `CobroAutoFn` → pey. **Nunca** se guarda en DynamoDB ni se escribe en
  los logs, ni completo ni en parte (sin teléfono válido el log dice solo el motivo y el número de pedido).
- **Sin cobros duplicados por reintentos:** el cobro automático solo se pide si el pedido se guardó por
  primera vez (si Shopify reenvía el webhook no se vuelve a pedir), `CobroAutoFn` no tiene reintentos
  asíncronos, y usa la misma reserva atómica que la página: si el pedido ya está pagado o ya tiene un cobro
  activo, no hace nada. El intento automático cuenta para el límite de 5 cobros.

### Datos protegidos

| Nivel | Dato | Dónde vive | Regla |
|---|---|---|---|
| 1 | Secretos (API key de pey, client secret de Shopify, `whsec_…`) | SSM SecureString | Cada Lambda lee solo los suyos; nunca en logs |
| 2 | **Número de teléfono** | Solo en memoria (webhook de Shopify → `CobroAutoFn` → pey; o navegador → página → pey) | Nunca en DynamoDB ni en logs (ni parcial) |
| 3 | Clave del pedido (`token` de Shopify, parámetro `k`) | DynamoDB solo como SHA-256 (`clave_hash`) | Nunca en claro ni en logs |
| 4 | Nombre, correo, dirección del cliente; CLABE y rastreo del pagador | No se guardan | Se ignoran al leer los webhooks |
- **Regla 7.3 (no engañar al pagador):** cada pantalla muestra el nombre de *tu tienda* en el encabezado
  y "Te cobra *tu tienda*" junto al monto,
  y que el cobro se procesa con pey vía CoDi (Banco de México).
- Secretos solo en **SSM Parameter Store (SecureString)**; cada Lambda solo puede leer los que necesita.

---

## 2. Lo que necesitas instalar (una sola vez, en Windows)

1. **Python 3.13**: https://www.python.org/downloads/ (marca *"Add python.exe to PATH"*).
2. **Node.js LTS**: https://nodejs.org/ (lo usa el CLI de CDK).
3. **AWS CLI v2**: https://aws.amazon.com/cli/
4. Abre **PowerShell** y pega:

```powershell
npm install -g aws-cdk
aws configure
```

En `aws configure` pon tu Access Key, Secret Key, región `us-east-2` y formato `json`.
(Si ya desplegaste `pey-hackaton`, esto ya lo tienes.)

---

## 3. Preparar el proyecto y correr las pruebas

En PowerShell, dentro de la carpeta `cobraya`:

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r requirements.txt -r requirements-dev.txt
pytest
```

Si PowerShell no te deja activar el entorno ("running scripts is disabled"), pega esto una vez y repite:

```powershell
Set-ExecutionPolicy -Scope CurrentUser -ExecutionPolicy RemoteSigned
```

Debe terminar con algo como `249 passed`.

---

## 4. Parámetros que debes crear en AWS (SSM Parameter Store)

CloudFormation/CDK **no puede crear parámetros SecureString con su valor**, así que los creas tú a mano.
El stack solo los lee por nombre cuando corre cada Lambda (con caché de 5 minutos: si cambias un valor,
se toma solo en ≤ 5 min, sin volver a desplegar).

| Nombre | Valor | De dónde sale |
|---|---|---|
| `/cobraya/shopify-client-id` | Client ID de tu app | Dev Dashboard de Shopify → tu app → Settings |
| `/cobraya/shopify-client-secret` | Client secret de tu app | Mismo lugar |
| `/cobraya/shop-domain` | p. ej. `mi-tienda-dev.myshopify.com` | URL de tu tienda de desarrollo |
| `/cobraya/pey-api-key` | API key de pey | Portal de pey → Developer |
| `/cobraya/pey-webhook-secret` | `whsec_...` | Portal de pey, al configurar el webhook de esa API key (paso 7) |

**Opción recomendada (consola, no deja el secreto en el historial de PowerShell):**
AWS Console → región **US East (Ohio)** → *Systems Manager* → *Parameter Store* → *Create parameter* →
nombre exacto de la tabla, *Tier: Standard*, *Type: SecureString*, *KMS key: aws/ssm (la predeterminada)*, pega el valor.

**Opción con PowerShell** (cambia el texto entre comillas; para actualizar uno que ya existe agrega `--overwrite`):

```powershell
aws ssm put-parameter --region us-east-2 --type SecureString --name /cobraya/shopify-client-id --value "PEGA_AQUI"
aws ssm put-parameter --region us-east-2 --type SecureString --name /cobraya/shopify-client-secret --value "PEGA_AQUI"
aws ssm put-parameter --region us-east-2 --type SecureString --name /cobraya/shop-domain --value "mi-tienda-dev.myshopify.com"
aws ssm put-parameter --region us-east-2 --type SecureString --name /cobraya/pey-api-key --value "PEGA_AQUI"
aws ssm put-parameter --region us-east-2 --type SecureString --name /cobraya/pey-webhook-secret --value "whsec_PEGA_AQUI"
```

Puedes desplegar antes de tener el secreto del webhook de pey; mientras falte, ese webhook responderá error.

---

## 5. Desplegar

1. Abre `cdk.json` y cambia el nombre de tu tienda (es lo que verá el cliente en el encabezado y en "Te cobra ...") y,
   si usaste otro nombre para el método de pago manual, ese también:

```json
"cobraya:comercio_nombre": "Hilo Norte",
"cobraya:codi_gateway_name": "Pagar con CoDi",
```

2. En PowerShell (con el entorno activado):

```powershell
cdk bootstrap
cdk deploy --outputs-file cdk-outputs.json
```

(`cdk bootstrap` solo se necesita la primera vez por cuenta/región; si ya lo hiciste para pey-hackaton en us-east-2, no pasa nada si lo repites.)
Escribe `y` cuando pregunte por los permisos. Al final verás:

```
CobraYaStack.PaginaPagoUrl     = https://xxxx.execute-api.us-east-2.amazonaws.com/prod/pagar
CobraYaStack.ShopifyWebhookUrl = https://xxxx.execute-api.us-east-2.amazonaws.com/prod/webhook/shopify
CobraYaStack.PeyWebhookUrl     = https://xxxx.execute-api.us-east-2.amazonaws.com/prod/webhook/pey
```

Quedan guardadas en `cdk-outputs.json` (no se sube a git). Para borrar todo: `cdk destroy`.

---

## 6. Configurar Shopify

Desde el 1 de enero de 2026 las *custom apps* se crean en el **Dev Dashboard** (https://dev.shopify.com/dashboard).

1. **Tienda de desarrollo:** créala desde el Dev Dashboard → *Dev stores*. Tiene que ser de la **misma
   organización** que la app; las tiendas creadas desde el admin de Shopify no cuentan
   ([fuente](https://shopify.dev/docs/apps/build/authentication-authorization/access-tokens/client-credentials-grant)).
2. **App:** en el Dev Dashboard crea una app, y en su versión pide los scopes **`read_orders`** y **`write_orders`**.
   Publica la versión e **instálala** en tu tienda de desarrollo. Copia el *Client ID* y el *Client secret*
   a SSM (paso 4).
3. **Método de pago manual:** en el admin de la tienda → *Configuración → Pagos → Métodos de pago manuales →
   Crear método de pago personalizado*.
   - Nombre (debe coincidir con `cobraya:codi_gateway_name`): **`Pagar con CoDi`**
   - Instrucciones de pago (texto fijo; el enlace de pago va en el correo, paso 6):

     ```
     Paga con CoDi desde tu celular: abre el botón "Pagar ahora con CoDi" de tu correo de confirmación.
     Te llegará la solicitud de cobro de "Hilo Norte" a la app de tu banco.
     Tu pedido quedará pendiente hasta que recibamos el pago.
     ```
     Los pedidos con este método se crean como *Pendientes*.
   - Si quieres, agrega: *"Te enviaremos la solicitud de cobro al celular que escribiste en el checkout."*
4. **Teléfono obligatorio en el checkout (para el cobro automático):** *Configuración → Finalizar compra
   (Checkout)* → en los campos del formulario, pon el **número de teléfono** como **Obligatorio**
   (teléfono de la dirección de envío y, si aparece, de la de facturación). Ese es el celular al que llega el
   cobro: conviene que el texto del campo pida *"Celular registrado en CoDi (10 dígitos)"* si tu tema lo
   permite. Si el pedido llega sin un celular válido no pasa nada malo: se guarda igual y el cliente paga
   desde el botón del correo.
5. **Webhook `orders/create`:** se registra con la mutación GraphQL `webhookSubscriptionCreate`
   (topic `ORDERS_CREATE`). Así queda firmado con el client secret de tu app. Con los parámetros ya en SSM y el
   stack desplegado, corre **una vez**:

   ```powershell
   python scripts\registrar_webhook.py https://xxxx.execute-api.us-east-2.amazonaws.com/prod/webhook/shopify
   ```
   (usa tu `ShopifyWebhookUrl`). Debe imprimir `Webhook registrado: gid://shopify/WebhookSubscription/...`.
   No crees el webhook desde *Configuración → Notificaciones → Webhooks* del admin: esos se firman con otra
   llave y Cobrado los rechazaría con 401.
6. **Correo de confirmación (respaldo; obligatorio: es el único enlace a la página de pago):** *Configuración → Notificaciones →
   Confirmación de pedido → Editar código*, y pega esto donde quieras que aparezca el botón (cambia la URL por
   tu `PaginaPagoUrl`). A nivel pedido no hay una variable con el método de pago, así que se revisan las
   transacciones:

   ```liquid
   {% assign pago_codi = false %}
   {% for transaction in transactions %}
     {% if transaction.gateway_display_name == "Pagar con CoDi" or transaction.gateway == "Pagar con CoDi" %}
       {% assign pago_codi = true %}
     {% endif %}
   {% endfor %}
   {% if pago_codi %}
     <p>Tu pedido #{{ order_number }} está pendiente de pago ({{ total_price | money }}).</p>
     {% assign cobraya_k = order_status_url | split: '/orders/' | last | split: '/' | first | split: '?' | first %}
     <p><a href="https://xxxx.execute-api.us-east-2.amazonaws.com/prod/pagar?pedido={{ order_number }}&k={{ cobraya_k | url_encode }}">Pagar ahora con CoDi</a></p>
   {% endif %}
   ```
   El enlace lleva el número de pedido (`pedido`) y la clave (`k`): el **token del pedido**, que es el
   segmento de `order_status_url` que va después de `/orders/` (`.../account/orders/<token>/authenticate?key=...`)
   y el mismo valor que el campo `token` del webhook `orders/create`. Antes se usaba el parámetro `key` de
   `order_status_url`, pero en la tienda real el webhook llega **sin** `key` en esa URL (el pedido se ignoraba
   con *"order_status_url sin key"*); por eso ahora la clave es el token. Sin `k` la página solo dice
   *"Abre el botón de pago que te llegó en tu correo de confirmación."* y la API responde 404 (no hay
   formulario para escribir el número de pedido). No compartas ese enlace: quien lo tenga puede ver el
   pedido y pedir cobros (que siempre van por el monto del pedido). Si en tu prueba el bloque no aparece,
   quita el `{% if pago_codi %}`/`{% endif %}` o cambia la condición por
   `{% if unique_gateways contains "Pagar con CoDi" %}`.

Fuentes de Shopify usadas (consultadas en diciembre 2026):
- Token por *client credentials grant* (`POST https://{tienda}.myshopify.com/admin/oauth/access_token`,
  `grant_type=client_credentials`, dura ~24 h, se guarda solo en memoria de la Lambda):
  https://shopify.dev/docs/apps/build/authentication-authorization/access-tokens/client-credentials-grant
- Versión estable de la API: **2026-10**: https://shopify.dev/docs/api/usage/versioning
- `orderMarkAsPaid(input: OrderMarkAsPaidInput!)` (`{"input": {"id": "gid://shopify/Order/..."}}`, scope `write_orders`):
  https://shopify.dev/docs/api/admin-graphql/latest/mutations/orderMarkAsPaid
- `webhookSubscriptionCreate(topic, webhookSubscription: {uri})`:
  https://shopify.dev/docs/api/admin-graphql/latest/mutations/webhookSubscriptionCreate
- HMAC de webhooks (`X-Shopify-Hmac-SHA256`, cuerpo crudo, client secret):
  https://shopify.dev/docs/apps/build/webhooks/subscribe/https
- Variables de notificaciones (`order_number`, `transactions`, `total_price`, `order_status_url`; todas
  disponibles en cualquier plantilla de notificación):
  https://help.shopify.com/en/manual/fulfillment/setup/notifications/email-variables
- Campo `token` en el payload de `orders/create`: https://shopify.dev/docs/api/webhooks/latest
  (comprobado con la Admin API en la tienda real: es el mismo token que aparece en el enlace del correo,
  `.../account/orders/<token>/authenticate?key=...`; el webhook real trae `order_status_url` sin `key`).
- `order.order_status_url` en Liquid ("The URL for the Order status page for the order."):
  https://shopify.dev/docs/api/liquid/objects/order

Para cambiar la versión de la API: `SHOPIFY_API_VERSION` en `cobraya/cobraya_stack.py`.

---

## 7. Configurar pey

1. En el portal de pey crea **una API key nueva solo para Cobrado** (cada API key tiene su propia URL de
   webhook; así no tocas la de pey-hackaton). Guárdala en `/cobraya/pey-api-key`.
2. En esa API key configura la URL del webhook = tu `PeyWebhookUrl` y copia el secreto `whsec_...`
   a `/cobraya/pey-webhook-secret`.

---

## 8. Probar con $0.01

1. En la tienda de desarrollo crea un producto de **$0.01 MXN** con **envío gratis** (si el producto no
   requiere envío, el checkout puede no pedir dirección ni teléfono y no habría cobro automático),
   para que el total sea exactamente $0.01. La tienda debe estar en **MXN**
   (Cobrado ignora pedidos en otra moneda).
2. Compra ese producto, escribe en el checkout **tu celular registrado en CoDi** (con o sin `+52`) y elige
   **"Pagar con CoDi"**. En el admin el pedido queda *Pendiente*.
3. **Sin abrir nada**, en unos segundos te llega la solicitud de cobro de `$0.01` a tu app bancaria
   (cobro automático). Acéptala: en Shopify el pedido pasa a **Pagado**.
4. Respaldo: abre en el celular el botón **"Pagar ahora con CoDi"** del correo de confirmación → debe mostrar
   `$0.01 MXN` (y "Esperando tu pago" mientras el cobro automático siga activo, o "Pago recibido" si ya pagaste).
   Prueba también abrir `PaginaPagoUrl` sin `&k=...` (o con otra `k`): no debe mostrar el pedido.
5. Haz otra compra **rechazando o dejando vencer** el cobro automático (~6.5 min): desde la página puedes
   reintentar con *Enviar cobro a mi celular* o con el QR desde la computadora.
6. Para probar sin cobro automático: despliega con `cdk deploy -c cobraya:cobro_automatico=false`
   (o ponlo en `false` en `cdk.json`); entonces el cobro solo sale desde la página.

Si algo falla, revisa los logs: AWS Console → CloudWatch → *Log groups* → los que empiezan con
`CobraYaStack-`. Los logs nunca muestran teléfonos, datos bancarios ni secretos.
Para ver un pedido: DynamoDB → tabla de `TableName` → *Explore items* → `pk = PEDIDO#1001`.

---

## 9. Ajustes y límites

| Qué | Dónde | Valor |
|---|---|---|
| Cobros máximos por pedido | `MAX_COBROS_POR_PEDIDO` en el stack | 5 |
| Vigencia del cobro push | pey (mínimo) | 360 s; se marca vencido a los 390 s |
| Vigencia del QR | `VIGENCIA_QR` en el stack | 600 s (nunca 0) |
| Reintentos a Shopify | Lambda de mantenimiento, cada minuto | hasta 60 intentos, luego `error_shopify` |
| Registros en DynamoDB | TTL | se borran solos a los 180 días |
| Cobro automático al crear el pedido | `cobraya:cobro_automatico` en `cdk.json` (o `-c` al desplegar) | `true`; con `false` no se crea `CobroAutoFn` y solo cobra la página |
| Nombre del titular en la página | `cobraya:titular_cuenta` en `cdk.json` (no es secreto) | Opcional; si tiene valor, "Revisa tu celular" y el QR muestran "En tu banco aparecerá como: …". Vacío: no se muestra |
| Concepto del cobro (lo que ve el banco) | `cobros.concepto` | `"{comercio} #{pedido}"`, máximo 19 caracteres (BBVA muestra solo ~19); si no cabe se recorta el nombre, nunca el número |

Costo: con tráfico de hackatón queda dentro de la capa gratuita (la regla de cada minuto son ~43 mil
ejecuciones cortas al mes).
