@echo off
rem Double-click to start NTTW Netboot. Extra arguments go to netboot.py serve.
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0start.ps1" %*
