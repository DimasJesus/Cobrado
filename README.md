<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="docs/img/logo-oscuro.png">
    <img src="docs/img/logo.png" alt="Cobrado" width="120">
  </picture>
</p>

<h1 align="center">Cobrado</h1>

<p align="center">
  <a href="https://github.com/DimasJesus/cobrado/actions/workflows/pruebas.yml"><img src="https://github.com/DimasJesus/cobrado/actions/workflows/pruebas.yml/badge.svg?branch=main" alt="Pruebas"></a>
</p>

<p align="center"><b>Cobros CoDi para tiendas Shopify: el cliente acepta el pago en la app de su banco y el pedido se marca como pagado solo. Sin comisión de tarjeta y sin revisar capturas de transferencias.</b></p>

> Proyecto para el bounty de Shopify del hackatón de **Pey**. El producto se llama **Cobrado**; en el código, el
> stack y los recursos de AWS se llama internamente **CobraYa** (`CobraYaStack`, parámetros `/cobraya/...`).

---

## Contenido

1. [Qué es y qué problema resuelve](#1-qué-es-y-qué-problema-resuelve)
2. [Requisitos del bounty](#2-requisitos-del-bounty)
3. [Cómo funciona](#3-cómo-funciona)
4. [Capturas](#4-capturas)
5. [Arquitectura](#5-arquitectura)
6. [Uso de la API de Pey](#6-uso-de-la-api-de-pey)
7. [Seguridad](#7-seguridad)
8. [Instalación](#8-instalación)
9. [Qué se configura fuera de AWS y por qué](#9-qué-se-configura-fuera-de-aws-y-por-qué)
10. [Entregable separable](#10-entregable-separable)
11. [Pruebas](#11-pruebas)
12. [Limitaciones](#12-limitaciones)
13. [Roadmap](#13-roadmap)
14. [Componentes de terceros](#14-componentes-de-terceros)
15. [Licencia](#15-licencia)

---

## 1. Qué es y qué problema resuelve

Las PyMEs mexicanas que venden en Shopify tienen hoy dos opciones para cobrar, y las dos duelen:

- **Tarjeta:** cada venta paga comisión del procesador, y muchos compradores no tienen tarjeta o no quieren usarla en línea.
- **Transferencia (SPEI):** sin comisión, pero el dueño tiene que pedir la captura del comprobante, compararla con
  su estado de cuenta y marcar el pedido a mano. Es lento, se presta a errores y a comprobantes falsos.

**Cobrado** agrega **CoDi** (Cobro Digital de Banco de México) como forma de pago en Shopify usando la API de Pey:

- El cobro llega como **notificación a la app bancaria** del comprador; no hay que copiar CLABEs ni montos.
- El pago se confirma con el **aviso firmado de Pey**, no con una captura.
- El pedido se **marca como pagado en Shopify automáticamente**.

## 2. Requisitos del bounty

| Requisito | Cómo se cumple | Archivo |
|---|---|---|
| **AWS CDK** | Toda la infraestructura está definida en CDK (Python): un solo stack, `CobraYaStack` | [`app.py`](app.py), [`cobraya/cobraya_stack.py`](cobraya/cobraya_stack.py) |
| **Lambda + API Gateway en Python** | 5 Lambdas en Python 3.13 detrás de un `RestApi` de API Gateway (`/pagar`, `/api/...`, `/webhook/shopify`, `/webhook/pey`) | [`cobraya/cobraya_stack.py`](cobraya/cobraya_stack.py) (infraestructura), [`lambda/`](lambda/) (código: `shopify_webhook.py`, `cobro_auto.py`, `pagina.py`, `pey_webhook.py`, `mantenimiento.py`) |
| **DynamoDB** | Una tabla (`CobraYaTabla`, pago por uso, `RETAIN`) con pedidos, cobros e idempotencia de pagos; índice `PorEstado` | [`cobraya/cobraya_stack.py`](cobraya/cobraya_stack.py) (tabla), [`lambda/pedidos.py`](lambda/pedidos.py) (acceso) |

## 3. Cómo funciona

### Para el cliente (3 pasos)

1. En el checkout elige **"Pagar con CoDi"** y deja su **celular**.
2. En segundos recibe una **notificación de su banco** con la solicitud de cobro (monto y concepto
   `"{tienda} #{pedido}"`).
3. **Acepta** en su app bancaria. Si tiene abierta la página de pago, cambia sola a **"Pago recibido"**.

### Para el dueño de la tienda

No hace nada: cuando Pey confirma el pago, Cobrado marca el pedido como **pagado** en Shopify
(`orderMarkAsPaid`). Si Shopify no responde, lo reintenta cada minuto.

### Respaldos (página de pago)

El correo de confirmación trae un botón **"Pagar ahora con CoDi"** que abre la página de pago del pedido:

- **Nueva solicitud** si la primera venció o la rechazó.
- **Otro número**, si el celular del checkout no tiene CoDi.
- **QR entre dispositivos**: la página en la computadora muestra un QR CoDi que se escanea con la app del banco.

Cada pedido admite como máximo 5 cobros y solo uno activo a la vez.

## 4. Capturas

Las capturas del flujo (checkout, notificación del banco, página de pago, QR, pedido pagado en Shopify y correo)
todavía no están en el repositorio. La lista de las que faltan está en [`docs/img/LEEME.md`](docs/img/LEEME.md).

## 5. Arquitectura

Todo corre en AWS (us-east-2), definido con **AWS CDK en Python**: API Gateway + 5 Lambdas (Python 3.13) +
DynamoDB + una regla de EventBridge.

```mermaid
flowchart LR
    subgraph Shopify
        CK[Checkout<br/>Pagar con CoDi]
        ADM[Admin GraphQL<br/>orderMarkAsPaid]
    end

    subgraph AWS["AWS (CDK)"]
        APIGW[API Gateway]
        SW[ShopifyWebhookFn]
        CA[CobroAutoFn]
        PP[PaginaPagoFn]
        PW[PeyWebhookFn]
        MT[MantenimientoFn]
        DB[(DynamoDB)]
        EB{{EventBridge<br/>cada minuto}}
        SSM[(SSM<br/>SecureString)]
    end

    subgraph Pey
        PN[POST /codi/pn<br/>cobro push]
        QR[POST /codi/qr<br/>QR CoDi]
        WH[Webhook de pago]
    end

    CLI[Celular / navegador<br/>del cliente]
    BANCO[App bancaria<br/>del cliente]

    CK -- "webhook orders/create (HMAC)" --> APIGW --> SW
    SW -- "pedido pendiente" --> DB
    SW -- "invocación asíncrona" --> CA --> PN
    CLI -- "GET /pagar + polling cada 3 s" --> APIGW --> PP
    PP --> PN
    PP --> QR
    PP <--> DB
    PN --> BANCO
    QR --> BANCO
    BANCO -- "acepta" --> WH
    WH -- "Standard Webhooks (firma)" --> APIGW --> PW
    PW -- "pagado (idempotente)" --> DB
    PW --> ADM
    EB --> MT
    MT -- "vence cobros / reintenta Shopify" --> DB
    MT --> ADM
    SSM -.-> SW & CA & PP & PW & MT
```

Estados de un pedido: `pendiente` → `cobro_enviado` → (`vencido` → nueva solicitud) →
`pagado_pendiente_shopify` → `pagado`. Casos raros: `revisar_monto` (llegó un monto distinto) y
`error_shopify` (Shopify falló 60 veces; se marca a mano).

| Componente | Responsabilidad |
|---|---|
| `ShopifyWebhookFn` | Verifica el HMAC de `orders/create`, guarda solo pedidos con "Pagar con CoDi" en MXN y dispara el cobro automático |
| `CobroAutoFn` | Envía el cobro push al celular del checkout (asíncrona, sin reintentos para no duplicar avisos) |
| `PaginaPagoFn` | Página de pago (HTML sin frameworks) y su API: estado, nueva solicitud push, QR |
| `PeyWebhookFn` | Verifica la firma de Pey, registra el pago una sola vez y marca el pedido en Shopify |
| `MantenimientoFn` | Cada minuto: marca vencidos los cobros sin pagar y reintenta Shopify |
| `lambda/pey_client.py` | Todo lo de Pey en un solo archivo |
| `lambda/shopify_client.py` | Todo lo de Shopify (HMAC, token por *client credentials*, GraphQL) |

## 6. Uso de la API de Pey

| Endpoint / mecanismo | Uso en Cobrado |
|---|---|
| `POST /codi/pn` (cobro push) | Cobro al celular: automático al crear el pedido y bajo demanda desde la página. Vigencia de 360 s (mínimo de Pey) |
| `POST /codi/qr` (QR CoDi) | Pago entre dispositivos. **Siempre con vigencia** (600 s): un QR sin vigencia no vence y podría pagarse varias veces |
| Webhook de pago | Única fuente de verdad del pago. Firma **Standard Webhooks** verificada (HMAC-SHA256, tolerancia de 300 s); si falla, 401 y no se hace nada |
| Referencia y metadata | Cada cobro lleva el número de pedido para ligar el aviso con el pedido |
| Idempotencia | Cada `transactionId` se procesa **una sola vez** (escritura condicional en DynamoDB). Un segundo pago para un pedido ya pagado se registra aparte para devolverlo |
| Validación de monto | El monto del cobro sale del pedido guardado (el total que mandó Shopify), nunca del navegador. Un aviso con monto distinto deja el pedido en `revisar_monto` |
| Concepto | `"{tienda} #{pedido}"`, máximo 19 caracteres para que el banco lo muestre completo; se recorta el nombre, nunca el número |

## 7. Seguridad

- **Webhooks firmados:** Shopify (HMAC-SHA256 con el client secret de la app, sobre el cuerpo crudo) y Pey
  (Standard Webhooks). Firma inválida → 401, sin efectos.
- **Token por enlace:** la página y su API exigen la clave del pedido (el `token` de Shopify, que llega solo en el
  correo de confirmación). En DynamoDB se guarda **únicamente su SHA-256** y se compara en tiempo constante. Sin la
  clave correcta la respuesta es la misma 404 que para un pedido inexistente: conocer el número de pedido no basta.
- **Secretos en SSM Parameter Store (SecureString):** cada Lambda tiene permiso solo para los parámetros que usa.
  Ningún secreto vive en el código, en `cdk.json` ni en variables de entorno.
- **CSP estricta** en la página: `default-src 'none'`, scripts y estilos solo con *nonce*, `frame-ancestors 'none'`,
  además de `X-Content-Type-Options: nosniff` y `Referrer-Policy: no-referrer`.
- **Límites en API Gateway:** 20 solicitudes/s en general y 2/s (ráfaga de 5) para crear cobros; máximo 5 cobros
  por pedido y uno activo a la vez.
- **Sin datos personales en la página ni en logs:** la página muestra solo número de pedido, monto, estado y QR. El
  teléfono solo viaja en memoria hacia Pey y nunca se guarda ni se escribe en logs (ni parcial). Nombre, correo,
  dirección, CLABE y clave de rastreo del pagador se ignoran.
- **Sin cobros duplicados:** reserva atómica en DynamoDB antes de cada cobro; el reenvío de un webhook de Shopify
  no genera otro cobro.
- **Datos conservados:** la tabla tiene `RemovalPolicy.RETAIN`, así que borrar el stack no borra pedidos ni pagos.

## 8. Instalación

### Requisitos

- Cuenta de AWS con credenciales configuradas (región **us-east-2**).
- Python 3.13, Node.js LTS y AWS CDK CLI (`npm install -g aws-cdk`).
- Una app de Shopify creada en el **Dev Dashboard** con scopes `read_orders` y `write_orders`, instalada en una
  tienda de la misma organización, con moneda **MXN**.
- Una API key de Pey dedicada a Cobrado, con su webhook.

### Pasos

1. **Entorno local y pruebas**

   ```bash
   python -m venv .venv
   source .venv/bin/activate        # Windows: .\.venv\Scripts\Activate.ps1
   pip install -r requirements.txt -r requirements-dev.txt
   pytest
   ```

2. **Parámetros SSM** (tipo *SecureString*, región us-east-2). El stack solo los lee por nombre:

   | Nombre | Contenido |
   |---|---|
   | `/cobraya/shopify-client-id` | Client ID de la app de Shopify |
   | `/cobraya/shopify-client-secret` | Client secret de la app de Shopify |
   | `/cobraya/shop-domain` | Dominio `*.myshopify.com` de la tienda |
   | `/cobraya/pey-api-key` | API key de Pey |
   | `/cobraya/pey-webhook-secret` | Secreto `whsec_...` del webhook de Pey |

3. **Configuración del despliegue**
   - En `cdk.json`: `cobraya:comercio_nombre` (nombre de la tienda que ve el cliente) y
     `cobraya:codi_gateway_name` (nombre del método de pago manual, por defecto `Pagar con CoDi`).
   - En `cdk.context.json` (no se sube a git): `cobraya:titular_cuenta`, el titular de la cuenta de Pey tal como lo
     muestra el banco. **Es obligatorio**: sin él, `cdk synth`/`cdk deploy` se detienen con un mensaje claro.

     ```json
     { "cobraya:titular_cuenta": "NOMBRE COMO LO MUESTRA EL BANCO" }
     ```

4. **Desplegar**

   ```bash
   cdk bootstrap        # solo la primera vez por cuenta/región
   cdk deploy --outputs-file cdk-outputs.json
   ```

   Las salidas `PaginaPagoUrl`, `ShopifyWebhookUrl` y `PeyWebhookUrl` quedan en `cdk-outputs.json` (ignorado por git).

5. **Webhooks**
   - Shopify (`orders/create`), firmado con el client secret de la app:
     `python scripts/registrar_webhook.py <ShopifyWebhookUrl>`.
     No lo crees desde *Configuración → Notificaciones* del admin: esos se firman con otra llave.
   - Pey: en el portal, configura `PeyWebhookUrl` como URL del webhook de la API key y guarda su secreto en SSM.

6. **Método de pago manual en Shopify:** *Configuración → Pagos → Métodos de pago manuales → Crear método de pago
   personalizado* con el nombre **`Pagar con CoDi`**. En *Configuración → Finalizar compra*, haz **obligatorio el
   teléfono** (es el celular al que llega el cobro automático).

7. **Botón en el correo de confirmación:** pega la plantilla [`docs/correo-confirmacion.liquid`](docs/correo-confirmacion.liquid)
   en *Configuración → Notificaciones → Confirmación de pedido*, con tu `PaginaPagoUrl`.

8. **Prueba de punta a punta:** un producto de $0.01 MXN con envío gratis, compra con "Pagar con CoDi" y tu celular
   registrado en CoDi, acepta el cobro y verifica que el pedido pase a *Pagado*.

## 9. Qué se configura fuera de AWS y por qué

CDK crea todo lo de AWS, pero algunas piezas viven en Shopify o en Pey y no se pueden crear desde un stack:

| Qué | Dónde | Por qué no está en CDK |
|---|---|---|
| **App de Shopify** (scopes `read_orders`, `write_orders`) | Dev Dashboard de Shopify | Las apps se crean y se instalan en la cuenta de Shopify; de ahí salen el client ID y el client secret |
| **Método de pago manual "Pagar con CoDi"** y teléfono obligatorio | Admin de la tienda → *Pagos* y *Finalizar compra* | Shopify no permite crear métodos de pago manuales por API |
| **Plantilla del correo de confirmación** ([`docs/correo-confirmacion.liquid`](docs/correo-confirmacion.liquid)) | Admin de la tienda → *Notificaciones* | Las plantillas de notificación solo se editan en el admin |
| **Webhook `orders/create` de Shopify** | Se registra con [`scripts/registrar_webhook.py`](scripts/registrar_webhook.py) | Necesita la URL que produce `cdk deploy`, y debe crearse con la app para que se firme con su client secret (los del admin se firman con otra llave) |
| **Webhook de pago de Pey** | Portal de Pey | Pey solo lo configura en su portal; también necesita la URL de `cdk deploy` |
| **Parámetros SSM** (`/cobraya/...`) | AWS SSM Parameter Store, a mano | Son secretos: si estuvieran en CDK quedarían en el código y en la plantilla de CloudFormation. El stack solo los lee por nombre |

## 10. Entregable separable

Cobrado se puede evaluar sin mezclarse con ningún otro proyecto (regla 15.4):

- **Repositorio propio:** todo el código está en este repo.
- **Stack propio:** `CobraYaStack`, que se despliega y se borra solo.
- **Tabla propia:** `CobraYaTabla`, que solo usa este stack.
- **API key de Pey propia:** una API key dedicada a Cobrado, con su propio webhook y su propio secreto en SSM.

## 11. Pruebas

**257 pruebas** (pytest) que cubren el flujo completo: webhooks y firmas, cobro automático, página y su API,
límites, vencimientos, idempotencia de pagos, reintentos a Shopify, concepto del cobro y la infraestructura CDK
(recursos, rutas, permisos, `RETAIN` de la tabla).

No usan nada real: AWS se simula con **moto**, Pey y Shopify con clientes falsos y los secretos son de prueba. Corren
sin red y sin credenciales.

```bash
pytest -q
```

GitHub Actions las corre en cada push y pull request a `main` ([`.github/workflows/pruebas.yml`](.github/workflows/pruebas.yml)).

## 12. Limitaciones

- **El pagador necesita CoDi activado** en la app de su banco.
- **El banco muestra como beneficiario al titular de la cuenta de Pey**, no a la tienda. Por eso la página muestra
  *"En tu banco aparecerá como: …"* y el concepto incluye el nombre de la tienda y el número de pedido.
- **Es un método de pago manual de Shopify**, no una pasarela nativa: el pedido nace *Pendiente* y Cobrado lo marca
  como pagado al recibir el aviso de Pey.
- **Una tienda por despliegue** (un dominio y unas credenciales de Shopify en SSM).
- **Vencimiento mínimo de 6 minutos** en los cobros push de Pey: un cobro rechazado o ignorado bloquea uno nuevo
  hasta que vence.
- **Sin reembolsos automáticos:** los pagos duplicados o con monto distinto se registran para revisión manual.

## 13. Roadmap

- **Botón "Pagar con CoDi" en la página de Gracias** con una extensión de Shopify (Checkout UI,
  `purchase.thank-you.block.render`). Diseño: la extensión envía el **session token** de Shopify (JWT firmado con el
  client secret) y el **número de confirmación** del pedido; el backend verifica ambos y emite una **clave temporal**
  de corta vida para abrir la página de pago, sin exponer el token del correo.
- **Multi-tienda:** credenciales por tienda e instalación por OAuth.
- **Reembolsos** desde Cobrado para pagos duplicados o cancelaciones.
- **Panel para el comerciante:** cobros, estados, pagos por revisar y conciliación.

## 14. Componentes de terceros

| Componente | Uso | Licencia |
|---|---|---|
| [AWS CDK](https://github.com/aws/aws-cdk) (`aws-cdk-lib` y CLI `aws-cdk`) | Infraestructura como código | Apache-2.0 |
| [constructs](https://github.com/aws/constructs) | Base de CDK | Apache-2.0 |
| [boto3](https://github.com/boto/boto3) / [botocore](https://github.com/boto/botocore) | SDK de AWS en las Lambdas (incluido en el runtime de Lambda) | Apache-2.0 |
| [pytest](https://github.com/pytest-dev/pytest) | Pruebas | MIT |
| [moto](https://github.com/getmoto/moto) | Simulación de AWS en las pruebas | Apache-2.0 |
| [Figtree](https://github.com/erikdkennedy/figtree) (vía Google Fonts) | Tipografía de la página de pago | SIL Open Font License 1.1 |
| GitHub Actions (`actions/checkout`, `actions/setup-python`, `actions/setup-node`) | Integración continua | MIT |

Qué existía antes del hackatón, qué se reutilizó y qué es de terceros: [`docs/declaracion-codigo.md`](docs/declaracion-codigo.md).

Las Lambdas usan solo la biblioteca estándar de Python más boto3. Servicios externos: API de Pey, API de Shopify y
Google Fonts (la página no envía *referrer*).

## 15. Licencia

© 2026 Jesús Dimas. Todos los derechos reservados.
