@echo off
chcp 65001 >nul
setlocal

:: Diretório deste script (funciona mesmo se chamado de outro lugar)
cd /d "%~dp0"

:: --- Encontra o Python automaticamente (sem depender do PATH) ---
set PYTHON_EXE=

for %%P in (
    "%LOCALAPPDATA%\Programs\Python\Python*\python.exe"
    "C:\Program Files\Python*\python.exe"
    "C:\Program Files (x86)\Python*\python.exe"
    "D:\Program Files\Python*\python.exe"
    "D:\Python*\python.exe"
) do (
    if exist "%%P" (
        set "PYTHON_EXE=%%P"
        goto :python_found
    )
)

:python_found
if not defined PYTHON_EXE (
    echo [ERRO] Python não encontrado.
    echo Verifique se o Python está instalado em https://python.org
    pause
    exit /b 1
)

:: Inicia o Enxame em segundo plano (sem janela de console visível)
echo Iniciando Enxame em segundo plano...
start "Enxame" /b "%PYTHON_EXE%" run_enxame.py --background --no-browser

echo.
echo ========================================
echo  ENXAME rodando em segundo plano
echo ========================================
echo Acesse: http://localhost:8765
echo.
echo Para encerrar: abra o Gerenciador de Tarefas
echo e finalize o processo "python.exe".
echo.
pause
