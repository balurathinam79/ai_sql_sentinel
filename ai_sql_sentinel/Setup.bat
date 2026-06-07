@echo off
:: ============================================================================
:: AI SQL Analyzer — Setup Launcher
:: Double-click this file to start the setup wizard.
:: ============================================================================
title AI SQL Analyzer Setup Wizard

echo.
echo  AI SQL Analyzer — Setup Wizard
echo  ================================
echo.

:: Check PowerShell is available
where powershell >nul 2>&1
if errorlevel 1 (
    echo  ERROR: PowerShell not found.
    echo  This wizard requires PowerShell 5.1 or higher.
    echo  Install it from: https://aka.ms/powershell
    pause
    exit /b 1
)

:: Run the wizard, bypassing execution policy for this session only
powershell.exe -NoProfile -ExecutionPolicy Bypass -File "%~dp0Install-AISQLAnalyzer.ps1"

if errorlevel 1 (
    echo.
    echo  The wizard exited with an error.
    echo  Re-run this file or open Install-AISQLAnalyzer.ps1 directly.
    pause
)
