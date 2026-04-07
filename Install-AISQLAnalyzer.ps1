#Requires -Version 5.1
<#
.SYNOPSIS
    AI SQL Analyzer — Interactive Setup Wizard
    Run this once on a new machine to install and configure everything.

.DESCRIPTION
    Guides you through every setup step with a simple numbered menu.
    Steps can be run in order (recommended for a fresh install) or
    individually to fix a specific problem.

    Right-click this file → "Run with PowerShell"
    OR from an Administrator PowerShell prompt:
        Set-ExecutionPolicy -Scope Process -ExecutionPolicy Bypass
        .\Install-AISQLAnalyzer.ps1

.NOTES
    Tested on: Windows Server 2019/2022, Windows 10/11
    Requires:  Internet access for downloads (Python, ODBC Driver, pip packages)
               Sysadmin rights on SQL Server for Steps 5 and 6
    Does NOT require: Any pre-installed software (the wizard installs it all)
#>

Set-StrictMode -Version Latest
$ErrorActionPreference = "Continue"   # Steps handle their own errors; do not kill the whole wizard

# ── Palette ──────────────────────────────────────────────────────────────────
function Write-Header {
    Clear-Host
    Write-Host ""
    Write-Host "  ╔══════════════════════════════════════════════════════════════╗" -ForegroundColor Cyan
    Write-Host "  ║          AI SQL Analyzer  —  Setup Wizard                   ║" -ForegroundColor Cyan
    Write-Host "  ║          Autonomous Performance Intelligence for SQL Server  ║" -ForegroundColor Cyan
    Write-Host "  ╚══════════════════════════════════════════════════════════════╝" -ForegroundColor Cyan
    Write-Host ""
}

function Write-Step   { param($n,$t) Write-Host "  [$n] $t" -ForegroundColor White }
function Write-Ok     { param($t)    Write-Host "  ✅  $t" -ForegroundColor Green }
function Write-Warn   { param($t)    Write-Host "  ⚠️   $t" -ForegroundColor Yellow }
function Write-Fail   { param($t)    Write-Host "  ❌  $t" -ForegroundColor Red }
function Write-Info   { param($t)    Write-Host "  ℹ️   $t" -ForegroundColor Cyan }
function Write-Prompt { param($t)    Write-Host "  >>> $t " -ForegroundColor Magenta -NoNewline }

function Pause-ForUser {
    Write-Host ""
    Write-Host "  Press Enter to continue..." -ForegroundColor DarkGray -NoNewline
    $null = Read-Host
}

# ── Locate project root ───────────────────────────────────────────────────────
$ScriptDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$ProjectRoot = $ScriptDir

# Verify we are in the right place
if (-not (Test-Path (Join-Path $ProjectRoot "detect_issues.py"))) {
    Write-Host ""
    Write-Fail "Cannot find detect_issues.py next to this script."
    Write-Host "  Place Install-AISQLAnalyzer.ps1 in the AI_SQL_Analyzer project root."
    Write-Host "  That is the folder containing detect_issues.py, requirements.txt, etc."
    Pause-ForUser
    exit 1
}

$EnvFile     = Join-Path $ProjectRoot ".env"
$EnvExample  = Join-Path $ProjectRoot ".env.example"
$VenvDir     = Join-Path $ProjectRoot "venv"
$PythonExe   = Join-Path $VenvDir "Scripts\python.exe"
$PipExe      = Join-Path $VenvDir "Scripts\pip.exe"

# ── Helper: read a value from .env ───────────────────────────────────────────
function Get-EnvValue {
    param([string]$Key)
    if (-not (Test-Path $EnvFile)) { return "" }
    $line = Get-Content $EnvFile | Where-Object { $_ -match "^$Key\s*=" } | Select-Object -First 1
    if ($line) { return ($line -split "=", 2)[1].Trim() }
    return ""
}

# ── Helper: set a value in .env ───────────────────────────────────────────────
function Set-EnvValue {
    param([string]$Key, [string]$Value)
    if (-not (Test-Path $EnvFile)) {
        if (Test-Path $EnvExample) {
            Copy-Item $EnvExample $EnvFile
            Write-Ok "Created .env from .env.example"
        } else {
            Set-Content $EnvFile ""
            Write-Ok "Created blank .env"
        }
    }
    $content = Get-Content $EnvFile -Raw
    if ($content -match "(?m)^$Key\s*=") {
        $content = $content -replace "(?m)^$Key\s*=.*", "$Key=$Value"
    } else {
        $content = $content.TrimEnd() + "`n$Key=$Value`n"
    }
    [System.IO.File]::WriteAllText($EnvFile, $content)  # -NoNewline is PS6+; WriteAllText works on PS5.1
}

# ── Helper: generate a secure random password ────────────────────────────────
function New-SecurePassword {
    # RNGCryptoServiceProvider works on Windows PowerShell 5.1 (.NET 4.x)
    $rng   = [System.Security.Cryptography.RNGCryptoServiceProvider]::new()
    $bytes = New-Object byte[] 20
    $rng.GetBytes($bytes)
    $rng.Dispose()
    return [Convert]::ToBase64String($bytes).Replace("+","x").Replace("/","y").Replace("=","z").Substring(0,20)
}

# ─────────────────────────────────────────────────────────────────────────────
# STEP FUNCTIONS
# ─────────────────────────────────────────────────────────────────────────────

function Step-CheckPython {
    Write-Header
    Write-Host "  STEP 1 — Check / Install Python 3.10+" -ForegroundColor Yellow
    Write-Host "  ─────────────────────────────────────────────────────────" -ForegroundColor DarkGray
    Write-Host ""
    Write-Info "Checking for Python 3.10 or higher..."

    $py = $null
    foreach ($cmd in @("python","python3","py")) {
        try {
            $ver = & $cmd --version 2>&1
            if ($ver -match "Python (\d+)\.(\d+)") {
                $major = [int]$matches[1]; $minor = [int]$matches[2]
                if ($major -gt 3 -or ($major -eq 3 -and $minor -ge 10)) {
                    Write-Ok "Found: $ver  ($cmd)"
                    $py = $cmd; break
                } else {
                    Write-Warn "Found $ver but need 3.10+. Will download."
                }
            }
        } catch {}
    }

    if (-not $py) {
        Write-Warn "Python 3.10+ not found."
        Write-Host ""
        Write-Info "Opening the Python download page in your browser..."
        Write-Info "Download the Windows installer (64-bit .exe)"
        Write-Info "IMPORTANT: Check 'Add Python to PATH' during install"
        Write-Host ""
        Start-Process "https://www.python.org/downloads/"
        Write-Host ""
        Write-Prompt "Press Enter AFTER you have installed Python and it is on your PATH"
        $null = Read-Host

        # Re-check
        foreach ($cmd in @("python","python3","py")) {
            try {
                $ver = & $cmd --version 2>&1
                if ($ver -match "Python 3\.(1[0-9]|[2-9]\d)") {
                    Write-Ok "Python confirmed: $ver"
                    $py = $cmd; break
                }
            } catch {}
        }
        if (-not $py) {
            Write-Fail "Python 3.10+ still not detected. Check that 'Add Python to PATH' was checked during install, then re-run this step."
            Pause-ForUser; return
        }
    }

    # Create venv
    if (Test-Path $PythonExe) {
        Write-Ok "Virtual environment already exists at venv\"
    } else {
        Write-Info "Creating virtual environment in venv\..."
        & $py -m venv $VenvDir
        Write-Ok "Virtual environment created"
    }
    Pause-ForUser
}

function Step-CheckODBC {
    Write-Header
    Write-Host "  STEP 2 — Check / Install ODBC Driver 17 for SQL Server" -ForegroundColor Yellow
    Write-Host "  ─────────────────────────────────────────────────────────" -ForegroundColor DarkGray
    Write-Host ""
    Write-Info "Checking for ODBC Driver 17 (or 18) for SQL Server..."

    $odbcReg = "HKLM:\SOFTWARE\ODBC\ODBCINST.INI"
    $found17 = $false; $found18 = $false
    try {
        $found17 = (Get-ChildItem $odbcReg -ErrorAction SilentlyContinue | Where-Object { $_.PSChildName -match "ODBC Driver 17" }) -ne $null
        $found18 = (Get-ChildItem $odbcReg -ErrorAction SilentlyContinue | Where-Object { $_.PSChildName -match "ODBC Driver 18" }) -ne $null
    } catch {}

    if ($found17) {
        Write-Ok "ODBC Driver 17 for SQL Server — installed"
    } elseif ($found18) {
        Write-Ok "ODBC Driver 18 for SQL Server — installed"
        Write-Info "If you use Driver 18, set DB_ODBC_DRIVER=ODBC Driver 18 for SQL Server in .env"
    } else {
        Write-Warn "ODBC Driver 17 or 18 not found."
        Write-Host ""
        Write-Info "Opening the Microsoft ODBC Driver download page..."
        Write-Info "Download 'Microsoft ODBC Driver 17 for SQL Server' for Windows x64"
        Write-Host ""
        Start-Process "https://learn.microsoft.com/en-us/sql/connect/odbc/download-odbc-driver-for-sql-server"
        Write-Host ""
        Write-Prompt "Press Enter AFTER you have installed the ODBC Driver"
        $null = Read-Host
        Write-Ok "Continuing — run Step 2 again to re-verify if needed"
    }
    Pause-ForUser
}

function Step-InstallPythonDeps {
    Write-Header
    Write-Host "  STEP 3 — Install Python Dependencies" -ForegroundColor Yellow
    Write-Host "  ─────────────────────────────────────────────────────────" -ForegroundColor DarkGray
    Write-Host ""

    if (-not (Test-Path $PythonExe)) {
        Write-Fail "Virtual environment not found. Run Step 1 first."
        Pause-ForUser; return
    }

    $reqFile = Join-Path $ProjectRoot "requirements.txt"
    if (-not (Test-Path $reqFile)) {
        Write-Fail "requirements.txt not found in $ProjectRoot"
        Pause-ForUser; return
    }

    Write-Info "Installing packages from requirements.txt..."
    Write-Info "(sentence-transformers downloads ~90MB on first run — this may take a few minutes)"
    Write-Host ""

    & $PipExe install -r $reqFile
    if ($LASTEXITCODE -eq 0) {
        Write-Ok "All Python dependencies installed successfully"
    } else {
        Write-Fail "pip install failed. Check internet connection and re-run."
    }
    Pause-ForUser
}

function Step-CreateEnv {
    Write-Header
    Write-Host "  STEP 4 — Create and Fill .env Credentials File" -ForegroundColor Yellow
    Write-Host "  ─────────────────────────────────────────────────────────" -ForegroundColor DarkGray
    Write-Host ""

    # Ensure .env exists
    if (-not (Test-Path $EnvFile)) {
        if (Test-Path $EnvExample) {
            Copy-Item $EnvExample $EnvFile
            Write-Ok "Created .env from .env.example"
        } else {
            Set-Content $EnvFile ""
            Write-Ok "Created blank .env"
        }
    } else {
        Write-Ok ".env already exists — updating values"
    }

    Write-Host ""
    Write-Host "  Fill in each credential below. Press Enter to keep the current value." -ForegroundColor DarkCyan
    Write-Host "  Type 'generate' for any password field to auto-generate a strong password." -ForegroundColor DarkCyan
    Write-Host ""

    # ── Anthropic API Key ─────────────────────────────────────────────────────
    $current = Get-EnvValue "ANTHROPIC_API_KEY"
    $masked  = if ($current -and $current.Length -gt 12) { $current.Substring(0,12) + "..." } else { "(not set)" }
    Write-Host "  Anthropic API Key" -ForegroundColor White
    Write-Host "  Get from: console.anthropic.com → API Keys" -ForegroundColor DarkGray
    Write-Host "  Current:  $masked" -ForegroundColor DarkGray
    Write-Prompt "New value (Enter to keep)"
    $val = Read-Host
    if ($val.Trim() -ne "") { Set-EnvValue "ANTHROPIC_API_KEY" $val.Trim() }
    Write-Host ""

    # ── SQL Server ────────────────────────────────────────────────────────────
    $currentServer = Get-EnvValue "DB_SERVER"
    Write-Host "  SQL Server Host" -ForegroundColor White
    Write-Host "  Format: SERVERNAME,1433  or  localhost,1434" -ForegroundColor DarkGray
    Write-Host "  Current: $(if($currentServer){$currentServer}else{'(not set)'})" -ForegroundColor DarkGray
    Write-Prompt "New value (Enter to keep)"
    $val = Read-Host
    if ($val.Trim() -ne "") { Set-EnvValue "DB_SERVER" $val.Trim() }
    Write-Host ""

    # ── Auth Mode ─────────────────────────────────────────────────────────────
    $currentAuth = Get-EnvValue "DB_AUTH_MODE"
    if (-not $currentAuth) { $currentAuth = "sql" }
    Write-Host "  Authentication Mode" -ForegroundColor White
    Write-Host "  Options: sql | windows | azuread" -ForegroundColor DarkGray
    Write-Host "  Current: $currentAuth" -ForegroundColor DarkGray
    Write-Prompt "New value (Enter to keep)"
    $val = Read-Host
    if ($val.Trim() -ne "") { Set-EnvValue "DB_AUTH_MODE" $val.Trim().ToLower() }
    $authMode = if ($val.Trim() -ne "") { $val.Trim().ToLower() } else { $currentAuth }
    Write-Host ""

    # ── SQL Password (only for sql mode) ─────────────────────────────────────
    if ($authMode -eq "sql" -or $authMode -eq "") {
        $currentPwd = Get-EnvValue "DB_PASSWORD"
        $hasPwd = $currentPwd -and $currentPwd.Trim() -ne ""
        Write-Host "  SQL Server Password (for opsinsights_svc)" -ForegroundColor White
        Write-Host "  Current: $(if($hasPwd){'(set)'}else{'(not set)'})" -ForegroundColor DarkGray
        Write-Prompt "New value / 'generate' / Enter to keep"
        $val = Read-Host
        if ($val.Trim().ToLower() -eq "generate") {
            $generated = New-SecurePassword
            Set-EnvValue "DB_PASSWORD" $generated
            Write-Ok "Generated password: $generated"
            Write-Warn "COPY THIS — you will need it in Step 6 for SQL Server setup"
        } elseif ($val.Trim() -ne "") {
            Set-EnvValue "DB_PASSWORD" $val.Trim()
        }
        Write-Host ""
    }

    # ── PostgreSQL Password ───────────────────────────────────────────────────
    $currentPgPwd = Get-EnvValue "PG_PASSWORD"
    $hasPgPwd = $currentPgPwd -and $currentPgPwd.Trim() -ne ""
    Write-Host "  PostgreSQL Password (for opsinsights_ro)" -ForegroundColor White
    Write-Host "  Current: $(if($hasPgPwd){'(set)'}else{'(not set)'})" -ForegroundColor DarkGray
    Write-Prompt "New value / 'generate' / Enter to keep"
    $val = Read-Host
    if ($val.Trim().ToLower() -eq "generate") {
        $generated = New-SecurePassword
        Set-EnvValue "PG_PASSWORD" $generated
        Write-Ok "Generated password: $generated"
        Write-Warn "COPY THIS — you will need it in Step 7 for PostgreSQL setup"
    } elseif ($val.Trim() -ne "") {
        Set-EnvValue "PG_PASSWORD" $val.Trim()
    }
    Write-Host ""

    # ── DB_TRUST_CERT ─────────────────────────────────────────────────────────
    $currentTrust = Get-EnvValue "DB_TRUST_CERT"
    if (-not $currentTrust) { $currentTrust = "no" }
    Write-Host "  DB_TRUST_CERT (certificate validation)" -ForegroundColor White
    Write-Host "  'no' = production (validates certificate) | 'yes' = local dev with self-signed cert only" -ForegroundColor DarkGray
    Write-Host "  Current: $currentTrust" -ForegroundColor DarkGray
    Write-Prompt "New value (Enter to keep, recommend 'no' for production)"
    $val = Read-Host
    if ($val.Trim() -ne "") {
        Set-EnvValue "DB_TRUST_CERT" $val.Trim().ToLower()
    } elseif (-not (Get-EnvValue "DB_TRUST_CERT")) {
        Set-EnvValue "DB_TRUST_CERT" "no"
    }
    Write-Host ""

    Write-Ok ".env updated. Run Step 9 (Preflight Check) when all steps are done."

    # Security reminder
    Write-Host ""
    Write-Host "  ─────────────────────────────────────────────────────────" -ForegroundColor DarkGray
    Write-Warn ".env must NEVER be committed to git or included in any zip."
    Write-Info ".env.example (blank template) is safe to share — .env is not."
    Write-Host "  ─────────────────────────────────────────────────────────" -ForegroundColor DarkGray

    Pause-ForUser
}

function Step-CheckPostgres {
    Write-Header
    Write-Host "  STEP 5 — Check / Install PostgreSQL with pgvector" -ForegroundColor Yellow
    Write-Host "  ─────────────────────────────────────────────────────────" -ForegroundColor DarkGray
    Write-Host ""
    Write-Info "Checking for PostgreSQL..."

    $psqlFound = $false
    try {
        $psqlVer = & psql --version 2>&1
        if ($psqlVer -match "PostgreSQL") {
            Write-Ok "Found: $psqlVer"
            $psqlFound = $true
        }
    } catch {}

    if (-not $psqlFound) {
        Write-Warn "psql not found on PATH."
        Write-Host ""
        Write-Host "  Two options:" -ForegroundColor White
        Write-Host ""
        Write-Host "  Option A — Docker (recommended, includes pgvector pre-installed):" -ForegroundColor Cyan
        Write-Host "    docker run -d --name pgvector -e POSTGRES_PASSWORD=yourpwd -p 5432:5432 pgvector/pgvector:pg16" -ForegroundColor Gray
        Write-Host ""
        Write-Host "  Option B — Native installer:" -ForegroundColor Cyan
        Write-Host "    https://www.postgresql.org/download/windows/" -ForegroundColor Gray
        Write-Host "    Then install pgvector: https://github.com/pgvector/pgvector" -ForegroundColor Gray
        Write-Host ""
        Write-Prompt "Press Enter once PostgreSQL is installed and running"
        $null = Read-Host
    }

    # Check Docker as fallback
    try {
        $dockerPg = & docker ps --filter "name=pgvector" --format "{{.Names}}" 2>&1
        if ($dockerPg -match "pgvector") {
            Write-Ok "Docker pgvector container is running"
        }
    } catch {}

    Pause-ForUser
}

function Step-SetupSQLServer {
    Write-Header
    Write-Host "  STEP 6 — SQL Server Setup (run as sysadmin)" -ForegroundColor Yellow
    Write-Host "  ─────────────────────────────────────────────────────────" -ForegroundColor DarkGray
    Write-Host ""
    Write-Info "This step requires sysadmin access to SQL Server."
    Write-Info "It creates the OpsInsights database and the opsinsights_svc service account."
    Write-Host ""

    $dbServer   = Get-EnvValue "DB_SERVER"
    $dbPassword = Get-EnvValue "DB_PASSWORD"

    if (-not $dbServer) {
        Write-Warn "DB_SERVER not set in .env — run Step 4 first."
        Pause-ForUser; return
    }

    Write-Host "  SQL Server: $dbServer" -ForegroundColor White
    Write-Host ""
    Write-Host "  This step will run in SSMS. Two scripts need to be executed:" -ForegroundColor DarkCyan
    Write-Host "    1. Create the OpsInsights database (if it does not exist)" -ForegroundColor Gray
    Write-Host "    2. SECURITY_login.sql — creates opsinsights_svc login and grants permissions" -ForegroundColor Gray
    Write-Host ""
    Write-Host "  ─── SQL to create the database ──────────────────────────" -ForegroundColor DarkGray
    Write-Host @"
    CREATE DATABASE OpsInsights
    COLLATE SQL_Latin1_General_CP1_CI_AS;
    GO
"@ -ForegroundColor Gray
    Write-Host ""

    if ($dbPassword) {
        Write-Host "  ─── SECURITY_login.sql ─────────────────────────────────" -ForegroundColor DarkGray
        Write-Info "Opening SECURITY_login.sql..."
        Write-Info "Replace <STRONG_PASSWORD_HERE> with: $dbPassword"
        Write-Host ""
        $secLoginPath = Join-Path $ProjectRoot "SECURITY_login.sql"
        if (Test-Path $secLoginPath) {
            # Open in Notepad so they can replace the password placeholder
            Write-Info "Opening SECURITY_login.sql in Notepad — replace the password placeholder, then run in SSMS"
            Start-Process notepad.exe $secLoginPath
        } else {
            Write-Warn "SECURITY_login.sql not found at: $secLoginPath"
        }
    }

    Write-Host ""
    Write-Warn "This step cannot be automated — it requires sysadmin rights in SSMS."
    Write-Info "Open SSMS, connect as sysadmin, run the two scripts above."
    Write-Host ""
    Write-Prompt "Press Enter when you have run both scripts in SSMS"
    $null = Read-Host
}

function Step-RunMigrations {
    Write-Header
    Write-Host "  STEP 7 — Apply Database Schema Migrations" -ForegroundColor Yellow
    Write-Host "  ─────────────────────────────────────────────────────────" -ForegroundColor DarkGray
    Write-Host ""

    if (-not (Test-Path $PythonExe)) {
        Write-Fail "Virtual environment not found. Run Steps 1 and 3 first."
        Pause-ForUser; return
    }

    Write-Info "Running: python preflight_setup.py --apply"
    Write-Host ""

    Set-Location $ProjectRoot
    & $PythonExe preflight_setup.py --apply

    if ($LASTEXITCODE -eq 0) {
        Write-Host ""
        Write-Ok "Migrations applied successfully"
        Write-Host ""
        Write-Info "Also applying migration 009 (AlertQuality table)..."
        $sql009 = Join-Path $ProjectRoot "database\sqlserver\009_create_alert_quality.sql"
        if (Test-Path $sql009) {
            Write-Info "Opening 009_create_alert_quality.sql in Notepad — run this in SSMS"
            Start-Process notepad.exe $sql009
        }
    } else {
        Write-Fail "preflight --apply failed. Check the output above."
        Write-Info "Common fixes:"
        Write-Info "  - DB_SERVER, DB_USER, DB_PASSWORD correct in .env?"
        Write-Info "  - ODBC Driver 17 installed? (Step 2)"
        Write-Info "  - opsinsights_svc created? (Step 6)"
    }
    Pause-ForUser
}

function Step-SetupPostgresKB {
    Write-Header
    Write-Host "  STEP 8 — Set Up PostgreSQL Runbook Knowledge Base" -ForegroundColor Yellow
    Write-Host "  ─────────────────────────────────────────────────────────" -ForegroundColor DarkGray
    Write-Host ""

    if (-not (Test-Path $PythonExe)) {
        Write-Fail "Virtual environment not found. Run Steps 1 and 3 first."
        Pause-ForUser; return
    }

    $pgPassword = Get-EnvValue "PG_PASSWORD"
    if (-not $pgPassword) {
        Write-Warn "PG_PASSWORD not set — run Step 4 first."
        Pause-ForUser; return
    }

    Write-Host "  Before running, create the PostgreSQL roles and database:" -ForegroundColor DarkCyan
    Write-Host ""
    Write-Host "  Run in psql as superuser:" -ForegroundColor Gray
    Write-Host @"
    CREATE ROLE opsinsights_admin LOGIN PASSWORD 'choose_admin_password';
    CREATE ROLE opsinsights_ro    LOGIN PASSWORD '$pgPassword';
    CREATE DATABASE opsinsights_kb OWNER opsinsights_admin;
    \c opsinsights_kb
    CREATE EXTENSION IF NOT EXISTS vector;
"@ -ForegroundColor Gray
    Write-Host ""
    Write-Host "  Then apply the schema:" -ForegroundColor DarkCyan
    Write-Host "    psql -U opsinsights_admin -d opsinsights_kb -f Postgreql_object.sql" -ForegroundColor Gray
    Write-Host ""
    Write-Prompt "Press Enter once the roles, database, and schema are set up"
    $null = Read-Host

    Write-Host ""
    Write-Info "Loading 13 runbooks (downloads ~90MB model on first run)..."
    Write-Host ""

    Set-Location $ProjectRoot
    & $PythonExe setup_knowledge_base.py

    if ($LASTEXITCODE -eq 0) {
        Write-Ok "Knowledge base ready"
    } else {
        Write-Fail "setup_knowledge_base.py failed."
        Write-Info "Check PG_HOST, PG_DATABASE, PG_USER, PG_PASSWORD in .env"
        Write-Info "Ensure pgvector extension is installed in opsinsights_kb"
    }
    Pause-ForUser
}

function Step-RunPreflight {
    Write-Header
    Write-Host "  STEP 9 — Run Preflight Verification" -ForegroundColor Yellow
    Write-Host "  ─────────────────────────────────────────────────────────" -ForegroundColor DarkGray
    Write-Host ""

    if (-not (Test-Path $PythonExe)) {
        Write-Fail "Virtual environment not found. Run Steps 1 and 3 first."
        Pause-ForUser; return
    }

    Write-Info "Running: python preflight_setup.py --check-only --verbose"
    Write-Host ""

    Set-Location $ProjectRoot
    & $PythonExe preflight_setup.py --check-only --verbose

    Write-Host ""
    if ($LASTEXITCODE -eq 0) {
        Write-Ok "Preflight PASSED — environment is fully configured"
        Write-Host ""
        Write-Info "Next steps:"
        Write-Info "  python detect_issues.py --no-ai    (smoke test, no API key needed)"
        Write-Info "  python detect_issues.py --demo     (AI analysis against synthetic incidents)"
        Write-Info "  python detect_issues.py            (first live analysis)"
    } else {
        Write-Warn "Preflight reported issues — see output above"
        Write-Info "Fix each ❌ item and re-run this step"
    }
    Pause-ForUser
}

function Step-RunTests {
    Write-Header
    Write-Host "  STEP 10 — Run Test Suite (289 tests, no database required)" -ForegroundColor Yellow
    Write-Host "  ─────────────────────────────────────────────────────────" -ForegroundColor DarkGray
    Write-Host ""

    if (-not (Test-Path $PythonExe)) {
        Write-Fail "Virtual environment not found. Run Steps 1 and 3 first."
        Pause-ForUser; return
    }

    Write-Info "Running: python run_tests.py"
    Write-Host ""

    Set-Location $ProjectRoot
    & $PythonExe run_tests.py

    if ($LASTEXITCODE -eq 0) {
        Write-Host ""
        Write-Ok "All tests passed"
    } else {
        Write-Host ""
        Write-Warn "Some tests failed — see output above"
        Write-Info "8 skipped tests are normal (they require ANTHROPIC_API_KEY)"
    }
    Pause-ForUser
}

function Step-SmokeTest {
    Write-Header
    Write-Host "  STEP 11 — Smoke Test (--no-ai, no API key required)" -ForegroundColor Yellow
    Write-Host "  ─────────────────────────────────────────────────────────" -ForegroundColor DarkGray
    Write-Host ""

    if (-not (Test-Path $PythonExe)) {
        Write-Fail "Virtual environment not found. Run Steps 1 and 3 first."
        Pause-ForUser; return
    }

    Write-Info "Running: python detect_issues.py --no-ai"
    Write-Host ""

    Set-Location $ProjectRoot
    & $PythonExe detect_issues.py --no-ai

    Write-Host ""
    Write-Info "Expected: ✅ Schema check passed, detectors run, no errors"
    Pause-ForUser
}

function Show-Status {
    Write-Header
    Write-Host "  CURRENT SETUP STATUS" -ForegroundColor Yellow
    Write-Host "  ─────────────────────────────────────────────────────────" -ForegroundColor DarkGray
    Write-Host ""

    # Python
    $pyOk = $false
    foreach ($cmd in @("python","python3","py")) {
        try { $v = & $cmd --version 2>&1; if ($v -match "3\.(1[0-9]|[2-9]\d)") { $pyOk = $true; break } } catch {}
    }
    if ($pyOk) { Write-Ok "Python 3.10+ installed" } else { Write-Fail "Python 3.10+ not found" }

    # Venv
    if (Test-Path $PythonExe) { Write-Ok "Virtual environment ready" } else { Write-Fail "Virtual environment not created" }

    # ODBC
    $odbcOk = $false
    try {
        $odbcOk = ((Get-ChildItem "HKLM:\SOFTWARE\ODBC\ODBCINST.INI" -ErrorAction SilentlyContinue) |
            Where-Object { $_.PSChildName -match "ODBC Driver 1[78]" }) -ne $null
    } catch {}
    if ($odbcOk) { Write-Ok "ODBC Driver installed" } else { Write-Fail "ODBC Driver 17/18 not found" }

    # .env
    $apiKey = Get-EnvValue "ANTHROPIC_API_KEY"
    $dbPwd  = Get-EnvValue "DB_PASSWORD"
    $pgPwd  = Get-EnvValue "PG_PASSWORD"
    $server = Get-EnvValue "DB_SERVER"
    if (Test-Path $EnvFile) { Write-Ok ".env file exists" } else { Write-Fail ".env not created" }
    if ($server)            { Write-Ok "DB_SERVER configured: $server" } else { Write-Fail "DB_SERVER not set" }
    if ($apiKey)            { Write-Ok "ANTHROPIC_API_KEY set" } else { Write-Warn "ANTHROPIC_API_KEY not set (needed for AI mode)" }
    if ($dbPwd)             { Write-Ok "DB_PASSWORD set" } else { Write-Fail "DB_PASSWORD not set" }
    if ($pgPwd)             { Write-Ok "PG_PASSWORD set" } else { Write-Warn "PG_PASSWORD not set (needed for runbooks)" }

    # Packages
    if (Test-Path $PipExe) {
        $pkgs = & $PipExe list --format=freeze 2>$null
        $hasAnthropic = $pkgs -match "^anthropic"
        $hasPyodbc    = $pkgs -match "^pyodbc"
        if ($hasAnthropic -and $hasPyodbc) { Write-Ok "Python packages installed" }
        elseif ($hasPyodbc)                { Write-Ok "Core packages installed (anthropic missing)" }
        else                               { Write-Fail "Packages not yet installed (run Step 3)" }
    }

    Write-Host ""
    Pause-ForUser
}

# ─────────────────────────────────────────────────────────────────────────────
# MAIN MENU
# ─────────────────────────────────────────────────────────────────────────────
while ($true) {
    Write-Header
    Write-Host "  This wizard installs and configures AI SQL Analyzer." -ForegroundColor DarkGray
    Write-Host "  For a fresh setup, run steps 1 → 11 in order." -ForegroundColor DarkGray
    Write-Host "  Individual steps can be re-run at any time to fix issues." -ForegroundColor DarkGray
    Write-Host ""
    Write-Host "  ─── Prerequisites ───────────────────────────────────────" -ForegroundColor DarkGray
    Write-Step " 1" "Check / Install Python 3.10+"
    Write-Step " 2" "Check / Install ODBC Driver 17 for SQL Server"
    Write-Step " 3" "Install Python dependencies  (pip install -r requirements.txt)"
    Write-Host ""
    Write-Host "  ─── Configuration ───────────────────────────────────────" -ForegroundColor DarkGray
    Write-Step " 4" "Create and fill .env credentials file"
    Write-Step " 5" "Check / Install PostgreSQL with pgvector"
    Write-Host ""
    Write-Host "  ─── Database Setup (requires sysadmin on SQL Server) ────" -ForegroundColor DarkGray
    Write-Step " 6" "SQL Server: create OpsInsights database + service account"
    Write-Step " 7" "Apply schema migrations  (preflight_setup.py --apply)"
    Write-Step " 8" "Set up PostgreSQL runbook knowledge base"
    Write-Host ""
    Write-Host "  ─── Verification ────────────────────────────────────────" -ForegroundColor DarkGray
    Write-Step " 9" "Run preflight check  (preflight_setup.py --check-only)"
    Write-Step "10" "Run test suite  (289 tests, no database required)"
    Write-Step "11" "Smoke test  (detect_issues.py --no-ai)"
    Write-Host ""
    Write-Host "  ─── Other ───────────────────────────────────────────────" -ForegroundColor DarkGray
    Write-Step " S" "Show current setup status"
    Write-Step " Q" "Quit"
    Write-Host ""
    Write-Prompt "Enter step number"
    $choice = Read-Host

    switch ($choice.Trim().ToUpper()) {
        "1"  { Step-CheckPython }
        "2"  { Step-CheckODBC }
        "3"  { Step-InstallPythonDeps }
        "4"  { Step-CreateEnv }
        "5"  { Step-CheckPostgres }
        "6"  { Step-SetupSQLServer }
        "7"  { Step-RunMigrations }
        "8"  { Step-SetupPostgresKB }
        "9"  { Step-RunPreflight }
        "10" { Step-RunTests }
        "11" { Step-SmokeTest }
        "S"  { Show-Status }
        "Q"  { Write-Host ""; Write-Ok "Goodbye."; Write-Host ""; exit 0 }
        default { Write-Warn "Invalid choice — enter a number 1–11, S, or Q" }
    }
}
