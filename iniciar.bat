@echo off
setlocal enabledelayedexpansion
chcp 65001 >nul
cd /d "%~dp0"

set "BACKEND_HOST=127.0.0.1"
set "BACKEND_PORT=8000"
set "FRONTEND_PORT=5173"
set "BACKEND_URL=http://%BACKEND_HOST%:%BACKEND_PORT%"
set "FRONTEND_URL=http://%BACKEND_HOST%:%FRONTEND_PORT%"

echo ============================================================
echo   Todos a MD - Inicio secuencial (1. Backend -> 2. Frontend)
echo ============================================================
echo.

if not exist ".venv\Scripts\python.exe" (
    echo [0/3] No se encontro .venv. Instalando dependencias con uv sync...
    uv sync
    if errorlevel 1 (
        echo [ERROR] Fallo uv sync. Verifica que uv este instalado y en el PATH.
        pause
        exit /b 1
    )
)

echo [1/3] Iniciando Backend (FastAPI + Uvicorn) en %BACKEND_URL% ...
start "Todos a MD - Backend (%BACKEND_PORT%)" cmd /k "cd /d ""%~dp0"" && .venv\Scripts\uvicorn.exe backend.main:app --host %BACKEND_HOST% --port %BACKEND_PORT% --reload"

echo [2/3] Esperando a que el Backend responda en %BACKEND_URL%/api/health ...
set "READY=0"
for /L %%i in (1,1,30) do (
    .venv\Scripts\python.exe -c "import urllib.request, sys; r = urllib.request.urlopen('%BACKEND_URL%/api/health', timeout=2); sys.exit(0 if r.status == 200 else 1)" >nul 2>&1
    if !errorlevel! EQU 0 (
        set "READY=1"
        goto :backend_ready
    )
    timeout /t 1 /nobreak >nul
)

:backend_ready
if "%READY%"=="0" (
    echo [ERROR] El Backend no respondio a tiempo en %BACKEND_URL%/api/health.
    echo Revisa la ventana "Todos a MD - Backend (%BACKEND_PORT%)".
    pause
    exit /b 1
)

echo [OK] Backend listo y saludable.
echo.
echo [3/3] Iniciando Frontend desacoplado en %FRONTEND_URL% ...
start "Todos a MD - Frontend (%FRONTEND_PORT%)" cmd /k "cd /d ""%~dp0"" && .venv\Scripts\python.exe -m http.server %FRONTEND_PORT% --bind %BACKEND_HOST% --directory frontend"

timeout /t 1 /nobreak >nul
start "" "%FRONTEND_URL%"

echo.
echo ============================================================
echo   Sistema iniciado correctamente:
echo   - Frontend Web:     %FRONTEND_URL%
echo   - Backend API:      %BACKEND_URL%
echo   - OpenAPI / Docs:   %BACKEND_URL%/docs
echo ============================================================
echo.
endlocal
