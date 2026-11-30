@echo off
chcp 65001 >nul
setlocal

:: Diretório deste script
cd /d "%~dp0"

:: --- Procura o Python automaticamente ---
set PYTHON_EXE=

for %%P in (
    "%LOCALAPPDATA%\Programs\Python\Python*\python.exe"
    "C:\Program Files\Python*\python.exe"
    "C:\Program Files (x86)\Python*\python.exe"
    "D:\Program Files\Python*\python.exe"
    "D:\Python*\python.exe"
) do if exist "%%P" if not defined PYTHON_EXE set "PYTHON_EXE=%%P"

if not defined PYTHON_EXE (
    echo [ERRO] Python nao encontrado automaticamente.
    echo Edite este .bat e defina PYTHON_EXE=Caminho\do\python.exe
    pause
    exit /b 1
)

echo [OK] Python: %PYTHON_EXE%
echo Iniciando Enxame em segundo plano...
start "" /b "%PYTHON_EXE%" run_enxame.py --background --no-browser

echo.
echo ========================================
echo  ENXAME rodando em segundo plano
echo ========================================
echo Acesse: http://localhost:8765
echo.
echo Para encerrar: Gerenciador de Tarefas -> finalizar python.exe
echo.
pause
