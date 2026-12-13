# Todos a MD — Conversor Web Asíncrono de PDF a Markdown (PlantUML + ASCII)

Sistema web rápido, *single-node* (sin Redis, RabbitMQ ni servicios externos) que convierte cada página de un PDF en imagen PNG, la procesa de forma asíncrona mediante un pool configurable de **1 a N proveedores / API keys de IA**, convierte diagramas a **PlantUML** y demás gráficos/fotos a **arte ASCII**, y va concatenando el resultado en **orden estricto (`1..N`)** con vista en vivo en el navegador.

Consulta [ARCHITECTURE.md](ARCHITECTURE.md) para el diseño completo, diagramas Mermaid y hoja de ruta para carpetas/DOCX/fotos.

## Características Principales

- **Procesamiento por página en streaming:** PyMuPDF (motor en C) convierte cada página a PNG y la envía a la cola interna inmediatamente sin esperar a que termine todo el PDF.
- **Orden garantizado (`1..N`):** Aunque la página 12 termine antes que la página 2, el archivo `<libro>.md` y la vista web siempre respetan el orden exacto del documento original.
- **Pool Multi-IA y Multi-API-Key (hot-swappable):**
  - Agrega, edita, activa/desactiva o elimina API keys desde la web sin reiniciar el servidor.
  - Compatible con **Google Gemini**, **OpenAI**, **OpenRouter**, **Groq**, **Ollama / vLLM** (cualquier endpoint OpenAI-compatible), **Anthropic Claude** y un proveedor **Mock** integrado para probar el sistema sin gastar créditos.
  - Rotación automática y *failover* cuando una key recibe `429 Rate Limit` o error temporal.
- **Dos modos de ejecución:**
  - `pool` (por defecto): varias IAs/keys procesan páginas distintas en paralelo (máxima velocidad).
  - `specialist_3ai`: delega cada página a 3 pasos especializados (OCR/Texto + Diagramas PlantUML/ASCII + Unificación) distribuidos entre las IAs disponibles (funciona tanto con 3 IAs como con 1 sola).
- **Vista en tiempo real (SSE):** Observa cómo aparecen las páginas en Markdown renderizado, vista cruda `.md`, previsualización PlantUML y estado individual de cada página sin esperar a que finalice el PDF completo.
- **Listo para crecer:** Arquitectura de *Ingestors* desacoplada que ya soporta `.pdf` e imágenes/fotos (`.png`, `.jpg`, `.webp`) y deja el contrato preparado para `.docx` y carpetas completas.

## Inicio Rápido (Windows — 1 clic con `iniciar.bat`)

Ejecuta doble clic o desde consola:

```powershell
.\iniciar.bat
```

El script `iniciar.bat` realiza el arranque ordenado automáticamente:
1. Instala dependencias con `uv sync` si no existe `.venv`.
2. Levanta **primero el Backend** (`http://127.0.0.1:8000`) y verifica `/api/health`.
3. Levanta **después el Frontend desacoplado** (`http://127.0.0.1:5173`) y abre el navegador.

Documentación interactiva OpenAPI (para conectar futuras vistas externas): **http://127.0.0.1:8000/docs**

### Inicio Manual (opcional)

```powershell
# 1. Instalar dependencias
uv sync

# 2. Backend
uv run uvicorn backend.main:app --host 127.0.0.1 --port 8000 --reload

# 3. Frontend desacoplado (en otra terminal)
.venv\Scripts\python.exe -m http.server 5173 --bind 127.0.0.1 --directory frontend
```

## Conectar Otras Vistas (API Headless + Client API Keys)

- El backend expone **CORS**, **OpenAPI (`/docs`)**, **`GET /api/capabilities`** y gestión de **`Client API Keys`** (`/api/client-keys`) desde la interfaz o la API.
- Para proteger la API cuando conectes otro frontend externo, define `REQUIRE_CLIENT_API_KEY=true` en `.env` y envía el header `X-API-Key: tmd_...` (o `?api_key=tmd_...` para SSE).

## Cómo Usarlo

1. En el panel **"Proveedores & API Keys"**, agrega una o varias API keys (por ejemplo, 3 keys de Gemini, o Gemini + OpenAI + OpenRouter). Si quieres probar la arquitectura al instante sin API key, activa el proveedor **Mock Local** incluido.
2. Arrastra o selecciona un archivo `.pdf` (o imagen/foto de nota).
3. Elige el modo (**Pool Paralelo** o **Pipeline 3 IAs por Página**) y presiona **Procesar**.
4. Observa en tiempo real cómo cada página pasa por `Renderizando → En cola → Procesando (IA X) → Listo` y se ensambla automáticamente en orden exacto.
5. Descarga el archivo final `<nombre>.md` o consulta los archivos individuales en `data/jobs/<job_id>/pages/`.

## Ejecutar Tests

```powershell
uv run pytest -v
```
