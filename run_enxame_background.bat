@echo off
chcp 65001 >nul
setlocal

:: Diretório deste script
cd /d "%~dp0"

:: ============================================================
:: CONFIGURAÇÃO: se o Python não for encontrado automaticamente,
:: edite a linha abaixo colocando o caminho completo do python.exe
:: Exemplo: set PYTHON_EXE=D:\Python\python.exe
:: ============================================================
set PYTHON_EXE=

:: --- Tenta encontrar o Python automaticamente ---

:: 1) No PATH do sistema
where python.exe >nul 2>&1
if not errorlevel 1 (
    for /f "tokens=*" %%P in ('where python.exe 2^>nul') do (
        if not defined PYTHON_EXE set "PYTHON_EXE=%%P"
        goto :python_found
    )
)

:: 2) Em locais comuns nos discos C: e D:
for %%D in (C D E) do (
    if exist "%%D:\Users" (
        for /f "delims=" %%P in ('dir /b /s "%%D:\Users\*\AppData\Local\Programs\Python\Python*\python.exe" 2^>nul') do (
            if not defined PYTHON_EXE set "PYTHON_EXE=%%P"
            goto :python_found
        )
    )
)

:: 3) Em Program Files
for %%D in (C D E) do (
    for /f "delims=" %%P in ('dir /b /s "%%D:\Program Files\Python*\python.exe" 2^>nul') do (
        if not defined PYTHON_EXE set "PYTHON_EXE=%%P"
        goto :python_found
    )
)

:python_found
if not defined PYTHON_EXE (
    echo.
    echo [ERRO] Python nao encontrado automaticamente.
    echo.
    echo Solucao 1: Instale o Python em https://python.org e marque "Add Python to PATH"
    echo Solucao 2: Edite este arquivo (.bat) e defina PYTHON_EXE no topo
    echo.
    pause
    exit /b 1
)

echo [OK] Python encontrado: %PYTHON_EXE%

:: Inicia o Enxame em segundo plano (sem janela de console visível)
echo Iniciando Enxame em segundo plano...
start "Enxame" /b "%PYTHON_EXE%" run_enxame.py --background --no-browser

echo.
echo ========================================
echo  ENXAME rodando em segundo plano
echo ========================================
echo Acesse: http://localhost:8765
echo.
echo Para encerrar: Gerenciador de Tarefas -> finalizar python.exe
echo.
pause
