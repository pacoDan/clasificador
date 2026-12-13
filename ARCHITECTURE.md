# Arquitectura del Sistema — Todos a MD

Sistema web asíncrono **single-node** de alto rendimiento para convertir archivos PDF (y extensible a carpetas con PDFs, DOCX, imágenes y fotos de notas) en documentos Markdown estructurados (`.md`), transformando gráficos/diagramas reconocibles a código **PlantUML** y el resto de ilustraciones/fotos/gráficos no-UML a **arte ASCII**, con visualización en tiempo real y garantía estricta del orden de páginas (`1..N`).

---

## 1. Decisiones de Stack (Máxima Velocidad + Cero Infraestructura Extra)

El cuello de botella en este sistema se divide en dos fases muy distintas:
1. **CPU-bound (rasterización PDF → PNG):** convertir cada página del PDF en imagen.
2. **I/O-bound (inferencia IA Vision):** enviar cada imagen a una o varias APIs externas de IA con latencias variables (1 s a 60+ s según densidad de diagramas/fotos).

| Capa | Tecnología | Por qué es la opción más rápida aquí |
| :--- | :--- | :--- |
| **Motor PDF → Imagen** | **PyMuPDF (`fitz`)** en C/C++ | Renderiza páginas en ~15–40 ms/página (5x–15x más rápido que Poppler/`pdf2image`), no requiere binarios externos y libera el GIL de Python para paralelizar en hilos (`ThreadPoolExecutor`). |
| **Orquestación & Concurrencia** | **Python `asyncio` + FastAPI + Uvicorn** | Concurrencia no bloqueante en un solo nodo, sin Redis, sin RabbitMQ y sin Celery. Maneja decenas o cientos de peticiones concurrentes a APIs de IA con memoria mínima. |
| **Cliente HTTP a IAs** | **`httpx.AsyncClient(http2=True)`** | Multiplexación HTTP/2, *connection pooling* persistente y timeouts independientes por página. |
| **Cola interna** | **`asyncio.Queue` (en memoria) + SQLite (`aiosqlite`)** | Cola *in-process* gratuita y de latencia sub-milisegundo; SQLite guarda estado de trabajos, páginas y proveedores/API keys sin servidores externos. |
| **Streaming en vivo al navegador** | **SSE (Server-Sent Events)** | Unidireccional, nativo del navegador, reconexión automática, empuja cada página `.md` al instante en que termina sin recargar ni esperar al resto del PDF. |
| **Frontend** | **SPA ligera (HTML5 + CSS + ES Modules)** | Arranque instantáneo servido por FastAPI, vista Markdown en vivo con preservación de orden `1..N`, renderizado PlantUML, vista cruda `.md` y gestión caliente (*hot-swap*) de API keys. |

---

## 2. Diagrama de Arquitectura

```mermaid
flowchart LR
    U["Usuario / Navegador Web"] -->|1. Sube PDF| API["FastAPI Backend"]
    API -->|2. Crea Job + Slots 1..N| DB[("SQLite + Disco data/jobs/<id>")]
    API -->|3. Lanza Pipeline Async| ING["Ingestor PDF (PyMuPDF ThreadPool)"]

    subgraph SingleNode["Mismo Nodo (Zero Brokers Externos)"]
        ING -->|"Página k -> page_000k.png (streaming, sin esperar al total)"| Q["asyncio.Queue (Cola In-Process)"]
        Q --> POOL["AI Worker Pool (1..N Workers / API Keys)"]

        subgraph Providers["Pool Multi-IA / Multi-Key (Hot-Swappable)"]
            P1["IA 1 (ej. Gemini Key A)"]
            P2["IA 2 (ej. OpenAI / Gemini Key B)"]
            P3["IA 3 (ej. OpenRouter / Anthropic / Ollama)"]
        end

        POOL <-->|HTTP/2 Async + Failover 429| P1
        POOL <-->|HTTP/2 Async + Failover 429| P2
        POOL <-->|HTTP/2 Async + Failover 429| P3

        POOL -->|"page_000k.md (PlantUML + ASCII)"| ASM["Ordered Markdown Assembler"]
        ASM -->|"Concatena estrictamente 1..N"| FS[("libro.md + pages/page_XXXX.md")]
        ASM -->|"Evento page_completed"| BUS["SSE Event Bus"]
    end

    BUS -->|"Streaming tiempo real (SSE)"| U
```

---

## 3. Cómo se Garantiza el Orden Exacto con Asincronismo No Lineal

Las páginas con muchos diagramas o fotos tardan mucho más que las páginas de solo texto. Por ejemplo, en `libro.pdf` (43 páginas):
- La página 1 (portada con foto) puede tardar 12 s.
- La página 2 (texto) puede terminar en 2 s.
- La página 5 (arquitectura compleja) puede tardar 25 s.
- La página 6 (texto) puede terminar en 3 s.

### Estrategia de Slots Ordenados (`Ordered Markdown Assembler`)
1. **Pre-creación de slots `1..N`:** Al abrir `libro.pdf`, PyMuPDF lee `page_count = 43` en < 5 ms y crea 43 registros indexados por `page_number` (`1..43`) con estado `pending`.
2. **Pipeline Streaming (Productor-Consumidor):** El *ingestor* rasteriza la página 1 → `pages/page_0001.png` y la encola de inmediato; los workers de IA empiezan a trabajar mientras el ingestor rasteriza la página 2, 3, ..., 43.
3. **Procesamiento 100% desacoplado e independiente:** Cada página tiene su propia petición HTTP/2, su propio *timeout* y sus propios reintentos con *exponential backoff* y rotación automática de API key ante errores `429` o `5xx`. Una página pesada nunca frena al resto.
4. **Almacenamiento individual + Ensamblado determinista:**
   - Al terminar la página `k`, se persiste `data/jobs/<job_id>/pages/page_000k.md` de forma atómica.
   - El **Ordered Markdown Assembler** (protegido por `asyncio.Lock` por documento) recorre los índices estrictamente en orden `1, 2, 3, ..., N` y reescribe atómicamente `data/jobs/<job_id>/<nombre_libro>.md` (usando archivo temporal + `os.replace` para evitar lecturas corruptas).
   - Así, sin importar si terminó primero la página 14, luego la 2 y al final la 1, **`libro.md` SIEMPRE queda concatenado en orden exacto `pagina1.md + pagina2.md + ... + pagina43.md`**.
5. **Vista Web en Tiempo Real (sin esperar al final):**
   - El frontend mantiene un arreglo fijo de `N` slots en memoria indexados por `page_number`.
   - Cada evento SSE (`page_rendered`, `page_processing`, `page_completed`, `page_error`, `document_updated`) actualiza únicamente su slot `k`.
   - El usuario puede leer en vivo el documento ensamblado en orden (viendo placeholders discretos para las páginas aún en proceso y el contenido ya disponible para las terminadas) o inspeccionar cualquier página individual junto a su imagen PNG original.

---

## 4. Dos Modos de Delegación Multi-IA (1 IA o 3+ IAs)

El motor soporta trabajar con **una sola API key / proveedor** o con **múltiples API keys / proveedores simultáneos**, en dos modos seleccionables por trabajo:

```mermaid
flowchart TD
    subgraph ModeA["Modo 1: Pool Paralelo (Más Rápido - Recomendado)"]
        QA["Página k"] --> W1["Worker IA 1"]
        QB["Página k+1"] --> W2["Worker IA 2"]
        QC["Página k+2"] --> W3["Worker IA 3"]
    end

    subgraph ModeB["Modo 2: Pipeline Especialista (3 IAs por Página)"]
        IMG["page_000k.png"] --> S1["Paso 1 (IA Texto/Layout): Extrae texto, tablas y placeholders de gráficos"]
        IMG --> S2["Paso 2 (IA Diagramas): Convierte UML -> PlantUML y fotos/gráficos -> ASCII"]
        S1 --> S3["Paso 3 (IA Ensamblador): Fusiona todo en un .md limpio y coherente"]
        S2 --> S3
    end
```

1. **Modo `pool` (Por defecto — máxima velocidad):**
   - Cada proveedor/API key habilitado aporta `max_concurrency` slots de trabajo.
   - Si hay **1 proveedor** con 1 key, corre como 1 proceso lógico (o `max_concurrency` peticiones paralelas).
   - Si hay **3 proveedores/keys** (ej. 3 keys de Gemini, o Gemini + OpenAI + OpenRouter), funcionan como **3 procesos concurrentes** consumiendo de la cola y repartiéndose las páginas dinámicamente (balanceo *least-busy* + *cooldown* automático ante `429 Rate Limit`).
2. **Modo `specialist_3ai` (3 etapas/IAs por página, ideal para páginas con muchísimos diagramas):**
   - Delega cada página en hasta 3 llamadas especializadas:
     1. **Especialista OCR & Estructura** (texto, títulos, listas, tablas, fórmulas).
     2. **Especialista Visual** (diagramas → PlantUML, ilustraciones/fotos → ASCII). *(Corre en paralelo al paso 1 usando otra IA del pool!)*
     3. **Especialista Unificador** (combina ambos resultados en el `.md` final sin duplicados).
   - Si el usuario configuró 3 IAs, distribuye cada rol entre las 3 IAs disponibles; si solo configuró 1 IA, reutiliza esa única IA automáticamente sin fallar.

---

## 5. Formato de Salida (`.md` + PlantUML + Arte ASCII)

Cada archivo `pages/page_XXXX.md` sigue reglas estrictas inyectadas en el prompt de sistema:
- **Texto, encabezados, tablas y ecuaciones:** Markdown estándar + LaTeX (`$...$`, `$$...$$`).
- **Diagramas reconocibles por UML** (flujo, secuencia, clases, casos de uso, componentes, arquitectura, estados, ER, mente/árbol, Gantt, red): bloque ` ```plantuml ` con `@startuml ... @enduml` válido.
- **Gráficos no reconocibles por UML** (fotos, mapas, ilustraciones artísticas, gráficas estadísticas complejas, capturas libres, notas manuscritas con dibujos): bloque ` ```text ` con representación **ASCII art** legible y proporcional + una breve leyenda descriptiva debajo.

---

## 6. Estructura de Archivos en Disco

```text
data/
├── todos_a_md.db                    # Estado de jobs, páginas y proveedores/API keys
└── jobs/
    └── <job_id>/
        ├── source/
        │   └── libro.pdf            # Archivo original subido
        ├── pages/
        │   ├── page_0001.png        # Imagen rasterizada de página 1
        │   ├── page_0001.md         # Markdown generado de página 1
        │   ├── page_0002.png
        │   ├── page_0002.md
        │   └── ...
        └── libro.md                 # Markdown concatenado final (orden exacto 1..N)
```

---

## 7. Patrones de Diseño para Máxima Extensibilidad (`Adapter` + `Command`)

Para que el sistema escale sin reescrituras al sumar nuevos proveedores de IA, carpetas con múltiples formatos (`.docx`, fotos, PDFs) u **otras vistas frontend externas**, el núcleo aplica dos patrones estructurales y de comportamiento:

### A. Patrón `Adapter` (`backend/adapters/`)
1. **`AIProviderAdapter` + `AIAdapterRegistry`** (`backend/adapters/ai_adapters.py`):
   - Contrato único `invoke(http, provider, AIInvocationRequest, image_b64) -> str`.
   - Adaptadores incluidos: `GeminiAdapter`, `OpenAICompatibleAdapter` (OpenAI, OpenRouter, Groq, Ollama, vLLM), `AnthropicAdapter`, `MockVisionAdapter`.
   - Agregar un nuevo proveedor (ej. AWS Bedrock, Vertex AI, Cohere) consiste únicamente en crear un nuevo `Adapter` y registrarlo en `AIAdapterRegistry`.
2. **`DocumentSourceAdapter`** (`backend/adapters/source_adapters.py` + `backend/ingestors/`):
   - Adapta cualquier formato de entrada a un flujo ordenado de imágenes PNG (`PageAsset`).
   - Implementados hoy: `PdfSourceAdapter` (PyMuPDF en *streaming*) e `ImageSourceAdapter` (fotos de notas con corrección EXIF).
   - Preparado para extensión: `DocxSourceAdapter` (`.docx`) y `FolderBatchSourceAdapter` (carpeta entera de PDFs, DOCX, imágenes y fotos).
3. **`MarkdownDiagramNormalizer`** (`backend/adapters/markdown_format.py`):
   - Adapta y normaliza la salida de cualquier LLM para garantizar que todo bloque UML (`@startuml...@enduml`) quede etiquetado como ```` ```plantuml ```` y los bloques de arte ASCII queden limpios dentro de ```` ```ascii ```` en cada `.md`.

### B. Patrón `Command` + `CommandBus` (`backend/commands/`)
Todas las operaciones de dominio se encapsulan como comandos ejecutables y auditables a través de `CommandBus`:
- `StartDocumentJobCommand`: valida fuente, pre-crea slots `1..N` y lanza el pipeline asíncrono.
- `AssembleDocumentCommand`: reensambla atómicamente `<libro>.md` en orden estricto `1..N`.
- `RetryPageCommand` / `CancelJobCommand`: control granular por página o trabajo.
- `CreateProviderCommand`, `UpdateProviderCommand`, `DeleteProviderCommand`: gestión caliente de API keys de IA + sincronización inmediata del pool.
- `CreateClientApiKeyCommand`, `RevokeClientApiKeyCommand`: gestión de API keys para clientes/vistas externas.

---

## 8. API Headless y Exposición de API Keys para Futuras Vistas

El backend está completamente desacoplado del frontend (CORS habilitado + OpenAPI en `/docs`) para que en el futuro puedas conectar cualquier otra vista (React, Next.js, Vue, Tauri, app móvil o CLI):

- **Descubrimiento automático:** `GET /api/capabilities` expone modos, adaptadores registrados, formatos soportados y rutas.
- **API Keys de proveedores IA:** `GET/POST/PUT/DELETE /api/providers` permite administrar en caliente las API keys de Gemini, OpenAI, OpenRouter, Anthropic, Ollama, etc.
- **Client API Keys (autenticación de vistas externas):**
  - `POST /api/client-keys` genera claves `tmd_...` (almacenadas con hash SHA-256).
  - `GET /api/client-keys` y `DELETE /api/client-keys/{id}` permiten listarlas y revocarlas.
  - Activando `REQUIRE_CLIENT_API_KEY=true` en `.env`, todas las rutas `/api/*` exigen el header `X-API-Key: <clave>` (o `Authorization: Bearer <clave>`, o `?api_key=` en streams SSE).
- **Inicio desacoplado (`iniciar.bat`):** levanta primero el **Backend** en `http://127.0.0.1:8000`, valida `/api/health` y solo cuando está listo inicia el **Frontend** en `http://127.0.0.1:5173`.
