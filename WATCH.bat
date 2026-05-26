@echo off
echo ============================================
echo   Centara Resorts - Auto Watcher
echo ============================================
echo.
echo Watching this folder for PDF changes...
echo Drop or replace PDF files and they will be
echo automatically uploaded.
echo.
echo Press Ctrl+C to stop.
echo.
python extract_availability.py --watch
