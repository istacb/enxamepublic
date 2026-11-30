@echo off
chcp 65001 >nul
setlocal

cd /d "%~dp0"

python --version >nul 2>&1
if not errorlevel 1 (
    set "PYTHON_EXE=python"
    goto :iniciar
)

set "PYTHON_EXE="

if exist "%LOCALAPPDATA%\Programs\Python\Python313\python.exe" set "PYTHON_EXE=%LOCALAPPDATA%\Programs\Python\Python313\python.exe"
if exist "%LOCALAPPDATA%\Programs\Python\Python312\python.exe" set "PYTHON_EXE=%LOCALAPPDATA%\Programs\Python\Python312\python.exe"
if exist "%LOCALAPPDATA%\Programs\Python\Python310\python.exe" set "PYTHON_EXE=%LOCALAPPDATA%\Programs\Python\Python310\python.exe"
if exist "%LOCALAPPDATA%\Programs\Python\Python314\python.exe" set "PYTHON_EXE=%LOCALAPPDATA%\Programs\Python\Python314\python.exe"

if not defined PYTHON_EXE (
    echo.
    echo ========================================
    echo   ERRO: Python nao encontrado
    echo ========================================
    echo.
    echo   O Python nao esta no PATH e nao foi encontrado automaticamente.
    echo   Instale em https://python.org ou edite este .bat e defina PYTHON_EXE.
    echo.
    pause
    exit /b 1
)

:iniciar
echo [OK] Python: %PYTHON_EXE%
echo Iniciando Enxame em segundo plano...
start "" /b "%PYTHON_EXE%" run_enxame.py --background

echo.
echo ========================================
echo   ENXAME rodando em segundo plano
echo ========================================
echo O navegador deve abrir automaticamente em http://localhost:8765
echo Se nao abrir, aguarde alguns segundos e acesse manualmente.
echo Para encerrar: Gerenciador de Tarefas -> finalizar python.exe
echo.
pause
