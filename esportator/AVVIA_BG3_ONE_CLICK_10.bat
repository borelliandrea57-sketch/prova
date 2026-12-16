@echo off
setlocal EnableExtensions
chcp 65001 >nul
cd /d "%~dp0"
title BG3 One-Click Character Exporter 1.0

echo ============================================================
echo  BG3 ONE-CLICK CHARACTER EXPORTER 1.0
echo ============================================================
echo.
echo Devi scegliere soltanto il file di salvataggio .LSV.
echo Il programma trova da solo Divine, Baldur's Gate 3, le mod e Blender.
echo Se Blender non e' installato, scarica una versione portatile ufficiale.
echo.
where py >nul 2>nul
if errorlevel 1 (
  where python >nul 2>nul
  if errorlevel 1 goto NOPY
  set "PY=python"
) else (
  set "PY=py -3"
)
%PY% --version
if errorlevel 1 goto NOPY

echo.
echo Controllo librerie Python (lz4, zstandard, Pillow)...
%PY% -c "import lz4.block, zstandard, PIL" >nul 2>nul
if errorlevel 1 (
  %PY% -m pip install --user lz4 zstandard Pillow
  if errorlevel 1 goto LIBERR
)

echo.
%PY% -u "%~dp0BG3_OneClick_Exporter_10.py"
set "EXIT_CODE=%ERRORLEVEL%"
echo.
if not "%EXIT_CODE%"=="0" (
  echo L'esportazione si e' fermata con codice %EXIT_CODE%.
  echo Controlla il report e il log nella cartella BG3_Exports sul Desktop.
) else (
  echo Esportazione terminata.
)
echo.
echo Premi un tasto per chiudere.
pause >nul
endlocal
exit /b

:NOPY
echo ERRORE: Python 3 non trovato. Installa Python 3 e riprova.
goto ENDERR
:LIBERR
echo ERRORE: impossibile installare le librerie Python necessarie.
:ENDERR
echo.
pause
endlocal
exit /b 1
