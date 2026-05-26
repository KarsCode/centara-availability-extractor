@echo off
echo ============================================
echo   Centara Resorts - Availability Uploader
echo ============================================
echo.
echo Processing all PDF files in this folder...
echo.
python extract_availability.py --auto
echo.
pause
