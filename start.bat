@echo off
chcp 65001 > nul
title PaperTrading Pro - Clon uCharts (Alpaca Real-Time)
echo ========================================================
echo      PAPERTRADING PRO - CLON uCHARTS (ALPACA EN VIVO)
echo ========================================================
echo Activos: 14 Tickers (GrialTrading + GeminiTradingBot)
echo Motor automatico: Take Profit, Stop Loss y Vencimientos
echo Servidor en ejecucion en: http://localhost:8055
echo.
start "" http://localhost:8055
python server.py
pause
