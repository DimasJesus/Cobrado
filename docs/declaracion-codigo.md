# Declaración de código

Qué código existía antes del hackatón, qué se reutilizó y qué es de terceros.

## 1. Código previo al hackatón

**Ninguno.** Todo el código de este repositorio se escribió durante el periodo del hackatón. El primer commit
(`Proyecto CDK base de CobraYa (us-east-2)`) es del 4 de diciembre de 2026 y el historial completo está en git.

## 2. Código reutilizado

| Qué | De dónde | Cuándo | Dónde está aquí |
|---|---|---|---|
| Patrón de verificación del webhook de Pey (firma Standard Webhooks: HMAC-SHA256 sobre `webhook-id.webhook-timestamp.cuerpo`, secreto `whsec_...` y tolerancia de tiempo) | Mi repositorio `pey-hackaton` | 2 de diciembre de 2026, **dentro del periodo del hackatón** | [`lambda/signature.py`](../lambda/signature.py) |

Es trabajo propio. No se reutilizó ningún otro código.

## 3. Componentes de terceros

Son los mismos de la sección [Componentes de terceros](../README.md#11-componentes-de-terceros) del README:

| Componente | Uso | Licencia |
|---|---|---|
| AWS CDK (`aws-cdk-lib` y CLI `aws-cdk`) | Infraestructura como código | Apache-2.0 |
| constructs | Base de CDK | Apache-2.0 |
| boto3 / botocore | SDK de AWS en las Lambdas (incluido en el runtime de Lambda) | Apache-2.0 |
| pytest | Pruebas | MIT |
| moto | Simulación de AWS en las pruebas | Apache-2.0 |
| Figtree (vía Google Fonts) | Tipografía de la página de pago | SIL Open Font License 1.1 |
| GitHub Actions (`actions/checkout`, `actions/setup-python`, `actions/setup-node`) | Integración continua | MIT |

Servicios externos: API de Pey, API de Shopify y Google Fonts.

## 4. Uso de herramientas de IA

Según la regla 9.3 de las bases, el uso de herramientas de IA no requiere declaración.
