# MS1 — PDF API Gateway

Propósito del MS1
-----------------
El MS1 (PDF API Gateway) es el punto de entrada único para los clientes
externos de la arquitectura de microservicios de gestión de documentos PDF.
Recibe las solicitudes y las deriva al microservicio correspondiente
(actualmente MS3 – PDF CRUD Service), devolviendo las respuestas al cliente.

Los tres endpoints públicos de documentos proxy hacia MS3:

- POST `/documents/` — recibir documento para procesamiento asíncrono
- GET `/documents` — listar documentos
- GET `/documents/{document_id}` — consultar documento

Además expone `GET /` (información del servicio) y `GET /health` (healthcheck).

Responsabilidades
-----------------
- Ser el punto de entrada único para los clientes.
- Recibir solicitudes externas y enrutarlas al microservicio correspondiente (MS3).
- Devolver las respuestas al cliente sin modificar su contenido de negocio.
- Propagar los códigos de estado y cuerpos de respuesta de MS3 (incluidos 4xx y 5xx).
- Convertir errores de conexión con MS3 en HTTP 502 Bad Gateway.
- Convertir timeouts de MS3 en HTTP 504 Gateway Timeout.
- Eliminar cabeceras hop-by-hop (RFC 7230) antes de reenviar solicitudes y respuestas.
- No implementar lógica de negocio propia (eso corresponde a MS2 y MS3).
- No conectarse directamente a MongoDB.
- No invocar directamente a MS2; MS1 solo deriva la recepción a MS3.

Arquitectura
------------
La recepción es asíncrona: MS1 deriva el archivo a MS3 y devuelve el ticket
cuando MS3 confirma la recepción. El resultado se consulta posteriormente.

```
Cliente → MS1 (API Gateway)
                │
                │ HTTP proxy (httpx) — solo llama a MS3
                ▼
                   MS3 (PDF CRUD Service)
                         │
                         └─ MongoDB + GridFS (recepción durable)
                            Solo MS3 alcanza a MongoDB
```

Relaciones entre servicios:

- **MS1 → MS3**: MS1 reenvía todas las solicitudes de documentos a MS3
  mediante `MS3_URL=http://crud-service:8000` (dentro de Docker).
- **Procesamiento posterior**: el worker aún no está activado; MS1 no espera
  la extracción durante la recepción.
- **MS3 → MongoDB**: MS3 persiste documentos en MongoDB mediante `MONGO_URL`.
  Solo MS3 alcanza a MongoDB.
- **MS2 → (nada)**: MS2 es stateless, no utiliza MongoDB ni llama a ningún
  otro servicio.
- **MS1 → MongoDB / MS2**: MS1 no tiene conectividad implementada con ninguno
  de los dos; solo alcanza a MS3 mediante `integration_net`.

Nota de red: MS1 y MS2 comparten la red `integration_net`, por lo que existe
conectividad de red técnicamente posible entre ellos. Sin embargo, MS1 **no
implementa llamadas directas a MS2**: todas las operaciones de documentos se
derivan a MS3.

Recepción actual
----------------
La recepción del PDF es asíncrona respecto de su extracción: MS3 persiste el
archivo y devuelve un ticket. El cliente consulta el estado mediante
`GET /documents/{document_id}`. El worker todavía no está activado, por lo que
esta descripción no implica que la extracción en segundo plano esté operativa.

Responsabilidades por microservicio
-----------------------------------
- **MS1 (pdfapigateway)**: recepción de solicitudes del cliente y proxy HTTP
  hacia MS3. No contiene lógica de negocio ni acceso a base de datos.
- **MS2 (pdfextractext)**: extracción de texto de PDF. Stateless, sin base de
  datos, expone `POST /extract`.
- **MS3 (pdfcrudservice)**: validación y recepción durable de documentos,
  persistencia en MongoDB/GridFS y autoridad sobre la deduplicación. La
  extracción no se ejecuta durante el POST.

Tecnologías
-----------
- FastAPI (framework web)
- uvicorn (servidor ASGI)
- httpx (cliente HTTP asíncrono hacia MS3)
- pydantic-settings (configuración mediante variables de entorno)
- uv (`uv run --env-file` para cargar la configuración local de desarrollo)
- pytest / pytest-asyncio (tests)

Estructura del proyecto
-----------------------
pdfapigateway/
├── Dockerfile
├── pyproject.toml
├── uv.lock
├── README.md
└── src/
    ├── __init__.py
    ├── main.py              # App FastAPI, GET / y GET /health
    ├── config/
    │   ├── __init__.py
    │   └── config.py        # Configuración (pydantic-settings)
    ├── api/
    │   ├── __init__.py
    │   └── gateway.py       # Router de proxy hacia MS3
    ├── services/
    │   ├── __init__.py
    │   └── ms3_client.py    # Cliente HTTP reutilizable hacia MS3 (lifespan)
    └── exceptions/
        └── __init__.py      # Paquete de excepciones (vacío)

Endpoints
---------

| Método | Ruta | Descripción | Deriva a MS3 |
|--------|------|-------------|--------------|
| GET | `/` | Información del servicio | No (propio de MS1) |
| GET | `/health` | Healthcheck básico de MS1 | No (propio de MS1) |
| POST | `/documents/` | Recibir documento | `POST /documents/` |
| GET | `/documents` | Listar documentos | `GET /documents` |
| GET | `/documents/{document_id}` | Consultar documento | `GET /documents/{id}` |

### Detalle de operaciones proxy

**POST `/documents/`** — Recibir documento
- Cuerpo: `multipart/form-data` con campo `file` (archivo PDF).
- Deriva a: `POST /documents/` de MS3.
- `202 Accepted`: recepción nueva o recuperación exitosa.
- `200 OK`: documento existente identificado mediante checksum.
- Ambas respuestas devuelven un ticket con `document_id`, `status`,
  `created_at` y `status_url`. El encabezado `Location` contiene la ruta de
  consulta anunciada, por ejemplo `/documents/507f1f77bcf86cd799439011`.
- El cliente consulta posteriormente el estado con
  `GET /documents/{document_id}`; el POST no espera la extracción.
- MS1 conserva el status, cuerpo y encabezados de respuesta de MS3.
- Ejemplo con curl (PowerShell):
  ```powershell
  Invoke-RestMethod -Uri "http://localhost:8080/documents/" -Method Post -Form @{ file = Get-Item ".\document.pdf" }
  ```

Ejemplo de ticket:

```json
{
  "document_id": "507f1f77bcf86cd799439011",
  "status": "pending",
  "created_at": "2026-11-28T12:00:00Z",
  "status_url": "/documents/507f1f77bcf86cd799439011"
}
```

`Location: /documents/507f1f77bcf86cd799439011`

**GET `/documents`** — Listar documentos
- Ruta pública y upstream canónica: `GET /documents` (sin barra final).
- Devuelve la lista de representaciones públicas en el orden enviado por MS3;
  una colección vacía se devuelve como `[]`.
- MS1 conserva el cuerpo, status y `Content-Type` de MS3.
- Ejemplo con curl (PowerShell):
  ```powershell
  Invoke-RestMethod -Uri "http://localhost:8080/documents" -Method Get
  ```

**GET `/documents/{document_id}`** — Consultar documento
- Ruta pública y upstream canónica: `GET /documents/{document_id}`.
- La ruta anunciada por `status_url` y `Location` se puede solicitar
  directamente a MS1; para el ejemplo anterior:
  `GET /documents/507f1f77bcf86cd799439011`.
- MS1 conserva literalmente el status, los bytes del cuerpo y `Content-Type`;
  la representación pública y la protección de campos internos son
  responsabilidad de MS3.
- Cada documento contiene exactamente: `id`, `filename`, `checksum`,
  `size_bytes`, `status`, `content`, `page_count`, `error_message`,
  `created_at` y `updated_at`.
- Estados oficiales: `uploading`, `pending`, `processing`, `completed` y
  `failed`. Los estados históricos desconocidos se conservan tal como los
  devuelve MS3.
- Para `uploading`, `pending` y `processing`, `content`, `page_count` y
  `error_message` son `null`. Para `completed`, `error_message` es `null`;
  para `failed`, `content` y `page_count` son `null` y MS3 devuelve un mensaje
  público seguro. En estados desconocidos, esos tres campos son `null`.

### Métodos de modificación no disponibles

`PATCH /documents/{document_id}` y `DELETE /documents/{document_id}` responden
`405 Method Not Allowed` mediante el enrutamiento local de MS1. No se reenvían
a MS3, independientemente del identificador o del cuerpo de la solicitud.

### Diferencia entre rutas `/documents` y `/documents/`

- `POST /documents/` (con slash final) se usa para recibir un documento.
- `GET /documents` (sin slash final) se usa para listar documentos.
- `GET /documents/{document_id}` se usa para consultar un documento.

Estas formas canónicas se mantienen como están implementadas en MS3 y
replicadas en MS1. Utilizarlas evita redirecciones por normalización de slash.

### Propagación de errores y cabeceras

- MS1 devuelve sin reinterpretar las respuestas HTTP recibidas de MS3, incluidos status, bytes del cuerpo y `Content-Type`; esto incluye errores como `400`, `404`, `405`, `413`, `422`, `429`, `500`, `502`, `503` y `504`. Un `405` de MS3 es distinto del rechazo local de `PATCH`/`DELETE`. MS1 no aplica una política propia de saneamiento al cuerpo de MS3.
- Los errores de comunicación que impiden recibir una respuesta se generan en MS1: un error de conexión (`httpx.ConnectError`, incluido un fallo de resolución/conexión) produce **502 Bad Gateway**; otros errores de solicitud/protocolo producen **502** genérico; un timeout HTTPX produce **504 Gateway Timeout**. Los detalles públicos de MS1 son genéricos y no incluyen la excepción HTTPX.
- `503 Service Unavailable` es una respuesta HTTP recibida de MS3 (por ejemplo, servicio o base de datos no disponible) y se propaga como respuesta upstream; no es la clasificación usada por MS1 para una conexión fallida. `502` generado por MS1 indica que no obtuvo una respuesta válida por un fallo de transporte. `504` generado por MS1 indica que HTTPX agotó el timeout aplicable.
- `MS3_TIMEOUT` configura el timeout HTTPX de cada llamada y vale `40` segundos por defecto. HTTPX aplica este valor a sus fases de conexión, lectura, escritura y espera de pool; no constituye necesariamente un límite absoluto de duración total si hay actividad de lectura que no excede el timeout entre operaciones.
- MS1 no reintenta automáticamente solicitudes ni respuestas HTTP de error. En particular, un timeout durante `POST` deja incierto el resultado: MS3 podría haber persistido el PDF aunque la respuesta no llegara a MS1. Si el cliente decide reenviar manualmente el mismo PDF, MS3 calcula el checksum y puede devolver el ticket del documento ya existente; MS1 no realiza consultas compensatorias ni deduplicación propia.
- Se eliminan las cabeceras hop-by-hop conocidas y las adicionales anunciadas por `Connection`. En solicitudes entrantes también se descartan `Host` y `Content-Length`; HTTPX genera el framing y el `Content-Length` correcto para el multipart reenviado. En respuestas se omiten `Content-Length` y datos de transporte para que el servidor genere el framing de salida. Se conservan encabezados end-to-end como `Content-Type`, `Location` y `Retry-After` sin reinterpretar sus valores.
- MS1 conserva las respuestas legítimas recibidas; no puede garantizar que un upstream defectuoso o comprometido no envíe cuerpos inseguros. La generación y sanitización de errores públicos de MS3 corresponde a MS3.

Variables de entorno
--------------------
| Variable | Valor por defecto (ejemplo) | Descripción | Obligatoria |
|----------|----------------------------|-------------|-------------|
| `MS3_URL` | `http://localhost:8001` | URL base de MS3 (solo la base, sin `/documents`) | No |
| `MS3_TIMEOUT` | `40` | Timeout HTTPX por fase de comunicación para llamadas a MS3; no necesariamente límite total de pared | No |
| `LOG_LEVEL` | `INFO` | Nivel de logging (DEBUG, INFO, WARNING, ERROR, CRITICAL) | No |

El listener de MS1 usa el puerto interno `8000`. En el Compose integrado, el
acceso público se realiza por Traefik en `127.0.0.1:8080`
(`TRAEFIK_PUBLIC_HOST_PORT`); MS1 no consume variables `APP_PORT` ni `HOST_PORT`.

**Diferencia entre URL local y URL interna de Docker:**
- Ejecución local (fuera de Docker): `MS3_URL=http://localhost:8001` (puerto publicado de MS3 en el host).
- Dentro de Docker: `MS3_URL=http://crud-service:8000` (nombre del servicio + puerto interno de MS3).

En ejecución local, cargar las variables del archivo central mediante
`uv run --env-file ../pdfinfraestructure/.env`. En la integración, Compose toma
`MS3_URL_DOCKER` de ese mismo archivo y lo inyecta como `MS3_URL`; el servicio
no carga archivos `.env` por su cuenta.

No incluir credenciales ni secretos en este archivo. Las credenciales de MongoDB residen en el `.env` de la raíz de integración y solo se usan por MS3.

La configuración de desarrollo se centraliza en `../pdfinfraestructure/.env.example`.

Instalación y ejecución
-----------------------

### Ejecución local (fuera de Docker)

Desde la carpeta `pdfapigateway/`, crear primero `pdfinfraestructure/.env`
copiando su `.env.example`. Para iniciar MS1 localmente:

```powershell
uv sync --dev
uv run --env-file ../pdfinfraestructure/.env uvicorn src.main:app --host 0.0.0.0 --port 8000
```

La aplicación estará disponible en `http://localhost:8000`.
Endpoint de verificación: `GET http://localhost:8000/health`

### Ejecución de la integración con Docker Compose

Desde la carpeta raíz `Integracion/`:

```powershell
docker compose -f docker-compose.integration.yml up -d
```

MS1 se alcanza a través de Traefik público en
`http://localhost:${TRAEFIK_PUBLIC_HOST_PORT:-8080}` (por defecto,
`http://localhost:8080`). Endpoint de verificación:
`GET http://localhost:8080/health`.

### Ejecución de pruebas

Desde la carpeta `pdfapigateway/`:

```powershell
uv run pytest -q
```

Resultado de referencia registrado el 09/11/2026: 43 pruebas aprobadas. Este
resultado puede cambiar con modificaciones futuras del código.

Puertos, redes y volúmenes
--------------------------

| Servicio | Puerto interno | Publicación en Compose integrado |
|----------|-----------------|-------------------------------|
| Traefik público | 80 | `127.0.0.1:8080` (configurable con `TRAEFIK_PUBLIC_HOST_PORT`) |
| MS1 (gateway-service) | 8000 | Sin publicación directa; acceso a través de Traefik |
| MS3 (crud-service) | 8000 | Sin publicación directa |
| MS2 (extract-service) | 8000 | Sin publicación directa; acceso interno a través de Traefik |
| MongoDB (db) | 27017 | Sin publicación al host |

### Redes Docker

| Red | Driver | Servicios | Nota |
|-----|--------|-----------|------|
| `integration_net` | bridge | MS1, MS3, MS2 | Comunicación síncrona entre servicios de aplicación |
| `db_net` | bridge (internal: true) | MongoDB, MS3 | Solo persistencia; MS1 y MS2 no alcanzan a MongoDB |

Nota: MS1 y MS2 comparten `integration_net`, por lo que existe conectividad de red técnicamente posible entre ellos. Sin embargo, MS1 no implementa llamadas directas a MS2.

### Volúmenes

| Volumen | Usado por | Propósito |
|---------|-----------|-----------|
| `mongo_data` | MongoDB (`db`) | Persistencia de datos de MongoDB (`/data/db`) |

MS1 no declara ningún volumen propio.

Healthcheck
-----------

`GET /health` devuelve el estado básico de MS1 (`{"status": "ok", "service": "ms1-gateway"}`). Es un healthcheck de **liveness** básico: solo verifica que el proceso de MS1 arranca y responde. **No verifica** la disponibilidad de MS3, MS2 ni MongoDB.

Parámetros del healthcheck en Docker (`docker-compose.integration.yml`):

| Parámetro | Valor |
|-----------|-------|
| `test` | `["CMD", "python", "-c", "import urllib.request; urllib.request.urlopen('http://localhost:8000/health')"]` |
| `interval` | 10s |
| `timeout` | 5s |
| `retries` | 5 |
| `start_period` | 10s |

MS1 depende de que `crud-service` (MS3) esté sano antes de arrancar (`condition: service_healthy`).

Recursos Docker
---------------

Límites y reservas declarados en `docker-compose.integration.yml` para MS1:

| Recurso | Límite | Reserva |
|---------|--------|---------|
| CPU | 1 | 0.25 |
| Memoria | 256M | 64M |

Para referencia de los demás servicios en el mismo compose:

| Servicio | Límite CPU | Límite Memoria | Reserva CPU | Reserva Memoria |
|----------|------------|----------------|-------------|-----------------|
| MongoDB | 2 | 1G | 0.5 | 256M |
| MS3 | 2 | 512M | 0.5 | 128M |
| MS2 | No declara límites | No declara límites | — | — |
| MS1 | 1 | 256M | 0.25 | 64M |

MS2 (`extract-service`) no tiene bloque `deploy.resources` en la configuración actual de `docker-compose.integration.yml`, por tanto no declara límites ni reservas de CPU/memoria.

Notas
-----
- Este documento refleja el estado implementado de MS1 (etapas 9.1 a 10.9). Los endpoints proxy hacia MS3 ya están completos.
- No modificar MS2 ni MS3. No incorporar MongoDB, Redis, RabbitMQ, Kafka ni workers en MS1.
- No realizar commits ni push hasta aprobación correspondiente.
