<#
.SYNOPSIS
  Scaffolds the AI_SQL_Analyzer modular structure for refactoring detect_issues.py safely.

.DESCRIPTION
  - Safe by default: does not overwrite files unless -Force
  - Optional backups with -Backup
  - Supports -WhatIf dry-run
  - Writes a SHA256 manifest for integrity checks
#>

[CmdletBinding(SupportsShouldProcess = $true)]
param(
  [string]$RootDir = "AI_SQL_Analyzer",
  [switch]$Force,
  [switch]$Backup,
  [string]$LogPath = ".\setup_project.log",
  [string]$ManifestPath = ".\AI_SQL_Analyzer_manifest.sha256"
)

Set-StrictMode -Version Latest
$ErrorActionPreference = "Stop"

function Write-Log {
  param([string]$Message, [ValidateSet("INFO","WARN","ERROR")][string]$Level="INFO")
  $ts = (Get-Date).ToString("yyyy-MM-dd HH:mm:ss")
  $line = "[$ts][$Level] $Message"
  Write-Host $line
  Add-Content -Path $LogPath -Value $line
}

function Ensure-Dir {
  param([string]$Path)
  if (-not (Test-Path -LiteralPath $Path)) {
    if ($PSCmdlet.ShouldProcess($Path, "Create directory")) {
      New-Item -ItemType Directory -Path $Path -Force | Out-Null
      Write-Log "Created directory: $Path"
    }
  }
}

function Backup-FileIfNeeded {
  param([string]$Path)
  if ($Backup -and (Test-Path -LiteralPath $Path)) {
    $stamp = (Get-Date).ToString("yyyyMMdd_HHmmss")
    $bak = "$Path.$stamp.bak"
    if ($PSCmdlet.ShouldProcess($Path, "Backup to $bak")) {
      Copy-Item -LiteralPath $Path -Destination $bak -Force
      Write-Log "Backed up: $Path -> $bak"
    }
  }
}

function Write-TextFile {
  param([string]$Path,[string]$Content)
  $dir = Split-Path -Parent $Path
  Ensure-Dir -Path $dir

  if (Test-Path -LiteralPath $Path) {
    if (-not $Force) {
      Write-Log "Skipped existing file (use -Force to overwrite): $Path" "WARN"
      return
    }
    Backup-FileIfNeeded -Path $Path
  }

  if ($PSCmdlet.ShouldProcess($Path, "Write file")) {
    $utf8NoBom = New-Object System.Text.UTF8Encoding($false)
    [System.IO.File]::WriteAllText($Path, $Content, $utf8NoBom)
    Write-Log "Wrote file: $Path"
  }
}

function Get-Sha256 {
  param([string]$Path)
  (Get-FileHash -Algorithm SHA256 -LiteralPath $Path).Hash.ToLower()
}

Write-Log "Starting setup_project.ps1 (RootDir=$RootDir, Force=$Force, Backup=$Backup)"
Ensure-Dir -Path $RootDir

$subdirs = @("config","data_sources","detectors","ai","knowledge_base","models","utils","persistence")
$files = @{}
$files["$RootDir\__init__.py"] = '"""AI_SQL_Analyzer package (scaffold)."""' + "`n"
$files["$RootDir\cli.py"] = @"
\"\"\"CLI entrypoint (scaffold). Use python detect_issues.py until the final phase.\"\"\"

def main():
    raise SystemExit(\"CLI not enabled yet. Run: python detect_issues.py\")

if __name__ == \"__main__\":
    main()
"@
foreach ($d in $subdirs) { $files["$RootDir\$d\__init__.py"] = "" }

# Placeholder module files to match the agreed structure
$files["$RootDir\config\settings.py"] = '"""Settings scaffold. Move env validation here verbatim during migration."""' + "`n"
$files["$RootDir\config\constants.py"] = '"""Constants scaffold. Move ISSUE_TYPE maps here verbatim."""' + "`n" + "ISSUE_TYPE_TO_RUNBOOK_TYPE = {}" + "`n"
$files["$RootDir\data_sources\connections.py"] = '"""Connections scaffold. Move connect_to_sql_server/connect_postgres here verbatim."""' + "`n"
$files["$RootDir\data_sources\sqlserver_live.py"] = '"""Live evidence collectors scaffold."""' + "`n"
$files["$RootDir\data_sources\sqlserver_snapshots.py"] = '"""Snapshot evidence collectors scaffold."""' + "`n"

$files["$RootDir\detectors\base.py"] = '"""Detector base scaffold."""' + "`n"
$files["$RootDir\detectors\jobs.py"] = '"""Job detectors scaffold."""' + "`n"
$files["$RootDir\detectors\blocking.py"] = '"""Blocking detectors scaffold."""' + "`n"
$files["$RootDir\detectors\deadlocks.py"] = '"""Deadlock detectors scaffold."""' + "`n"
$files["$RootDir\detectors\resources.py"] = '"""Resource detectors scaffold."""' + "`n"
$files["$RootDir\detectors\cdc.py"] = '"""CDC detectors scaffold."""' + "`n"

$files["$RootDir\ai\client.py"] = '"""AI client scaffold."""' + "`n"
$files["$RootDir\ai\prompts.py"] = '"""Prompt templates scaffold."""' + "`n"
$files["$RootDir\ai\sanitization.py"] = '"""Sanitization scaffold."""' + "`n"

$files["$RootDir\knowledge_base\embeddings.py"] = '"""Embeddings scaffold."""' + "`n"
$files["$RootDir\knowledge_base\retrieval.py"] = '"""Runbook retrieval scaffold."""' + "`n"
$files["$RootDir\knowledge_base\correlation.py"] = '"""Correlation scaffold."""' + "`n"

$files["$RootDir\models\detection.py"] = '"""Detection models scaffold."""' + "`n"
$files["$RootDir\models\incident.py"] = '"""Incident models scaffold."""' + "`n"

$files["$RootDir\utils\time_utils.py"] = '"""Time utils scaffold."""' + "`n"
$files["$RootDir\utils\text_utils.py"] = '"""Text utils scaffold."""' + "`n"
$files["$RootDir\utils\validation.py"] = '"""Validation utils scaffold."""' + "`n"

$files["$RootDir\persistence\storage.py"] = '"""Persistence storage scaffold."""' + "`n"

foreach ($k in $files.Keys) { Write-TextFile -Path $k -Content $files[$k] }

# Manifest
$written = @()
foreach ($k in $files.Keys) { if (Test-Path -LiteralPath $k) { $written += "$(Get-Sha256 $k)  $k" } }
if ($PSCmdlet.ShouldProcess($ManifestPath, "Write manifest")) {
  $written | Set-Content -Path $ManifestPath
  Write-Log "Wrote manifest: $ManifestPath"
}

Write-Log "Setup completed."
Write-Host ""
Write-Host "Next:"
Write-Host "  - Dry run:   .\setup_project.ps1 -WhatIf"
Write-Host "  - Install:   .\setup_project.ps1"
Write-Host "  - Overwrite: .\setup_project.ps1 -Force -Backup"
