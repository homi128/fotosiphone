@echo off
chcp 65001 >nul
cd /d "%~dp0"
echo Creando PasarFotos.exe (solo se hace una vez, en un PC con Python)...
python -m pip install --upgrade --quiet pymobiledevice3 pyinstaller
python -m PyInstaller --onefile --console --name PasarFotos --collect-all pymobiledevice3 pasar_fotos.py
echo.
echo Listo: el programa quedo en la carpeta "dist\PasarFotos.exe"
echo Ese .exe funciona en cualquier PC con Windows, sin instalar Python.
pause
