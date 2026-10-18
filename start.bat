@echo off
chcp 65001 > nul
title OptionSim Pro - Servidor Real-Time
echo ========================================================
echo        OPTIONSIM PRO - PAPER TRADING REAL-TIME
echo ========================================================
echo Conectando con datos reales de mercado (Yahoo Finance)...
echo Servidor en ejecucion en: http://localhost:8000
echo.
python server.py
pause
