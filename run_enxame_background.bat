@echo off
chcp 65001 >nul
setlocal

:: Diretório deste script
cd /d "%~dp0"

:: Verifica se o Python está disponível
where python >nul 2>&1
if errorlevel 1 (
    echo [ERRO] Python não encontrado no PATH.
    echo Instale o Python em https://python.org e tente novamente.
    pause
    exit /b 1
)

:: Inicia o Enxame em segundo plano (sem janela de console visível)
echo Iniciando Enxame em segundo plano...
start "Enxame" /b python run_enxame.py --background --no-browser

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
