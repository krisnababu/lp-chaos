# DiskSpd Stress Test Script - Parameterized with Tiered Path Strategy
param(
    [Parameter(Mandatory=$true)]
    [string]$DiskSpdExePath,                     # Path to diskspd.exe (required)
    [string]$TestBaseDir = "",                   # Auto-detect (HOMEDRIVE -> TEMP)
    [int]$Threads = 8,                           # Number of threads
    [int]$OutstandingIOs = 64,                   # Outstanding I/O operations
    [string]$BlockSize = "8K",                   # Block size (8K, 4K, etc.)
    [int]$WritePercentage = 90,                  # Write percentage (0-100)
    [int]$DurationSec = 1800,                    # Test duration in seconds
    [switch]$Random = $true,                     # Random I/O pattern
    [string]$TestFileSize = "8G",                # Test file size
    [int]$Iterations = 1,                        # Number of iterations
    [int]$SleepBetweenIterations = 5,            # Sleep between iterations (seconds)
    [switch]$Continuous = $false                 # Run continuously until stopped (Ctrl+C)
)

# --- VALIDATE DiskSpd PATH ---
if (-not (Test-Path $DiskSpdExePath)) {
    Write-Host "Error: DiskSpd.exe not found at: $DiskSpdExePath" -ForegroundColor Red
    Write-Host "Expected path: $DiskSpdExePath" -ForegroundColor Yellow
    Write-Host "Download from: https://github.com/microsoft/diskspd/releases" -ForegroundColor Cyan
    exit 1
}

# --- RESOLVE TEST BASE DIRECTORY (Tiered Strategy) ---
if ([string]::IsNullOrEmpty($TestBaseDir)) {
    # 1. Try HOMEDRIVE (preferred)
    if ($env:HOMEDRIVE) {
        $TestBaseDir = "$env:HOMEDRIVE\diskspd-logs"

        # Check write permission
        $PermissionOK = $false
        try {
            New-Item -Path $TestBaseDir -ItemType Directory -Force -ErrorAction SilentlyContinue | Out-Null
            $TestCheckFile = Join-Path $TestBaseDir ".diskspd-test-write-permission"
            [System.IO.File]::WriteAllText($TestCheckFile, "test")
            Remove-Item $TestCheckFile -Force -ErrorAction SilentlyContinue
            $PermissionOK = $true
        } catch {
            Write-Host "Warning: Permission denied on $TestBaseDir" -ForegroundColor Yellow
            $PermissionOK = $false
        }

        # 2. Fall back to TEMP if permission issues
        if (-not $PermissionOK) {
            Write-Host "Falling back to temp directory..." -ForegroundColor Yellow
            $TestBaseDir = Join-Path $env:TEMP "diskspd-logs"
        }
    } else {
        # 3. Use TEMP if HOMEDRIVE not available
        $TestBaseDir = Join-Path $env:TEMP "diskspd-logs"
    }
}

# Create test directory
if (-not (Test-Path $TestBaseDir)) {
    try {
        New-Item -Path $TestBaseDir -ItemType Directory -Force -ErrorAction Stop | Out-Null
    } catch {
        Write-Host "Error: Cannot create test directory $TestBaseDir : $_" -ForegroundColor Red
        exit 1
    }
}

$TestFilePath = Join-Path $TestBaseDir "diskspd-test.dat"
$LogFilePath = Join-Path $TestBaseDir "diskspd.log"

# --- INPUT VALIDATION ---
if ($WritePercentage -lt 0 -or $WritePercentage -gt 100) {
    Write-Host "Error: WritePercentage must be between 0 and 100" -ForegroundColor Red
    exit 1
}

if ($Iterations -lt 1) {
    Write-Host "Error: Iterations must be at least 1" -ForegroundColor Red
    exit 1
}

# --- CONFIGURATION DISPLAY ---
Write-Host "`n" -ForegroundColor Cyan
Write-Host "================ DiskSpd Stress Test Configuration ================" -ForegroundColor Cyan
Write-Host "  DiskSpd Exe          : $DiskSpdExePath"
Write-Host "  Test Base Dir        : $TestBaseDir"
Write-Host "  Test File            : $TestFilePath"
Write-Host "  Log File             : $LogFilePath"
Write-Host ""
Write-Host "  Threads              : $Threads"
Write-Host "  Outstanding I/Os     : $OutstandingIOs"
Write-Host "  Block Size           : $BlockSize"
Write-Host "  Write Percentage     : $WritePercentage%"
Write-Host "  I/O Pattern          : $(if ($Random) { 'Random' } else { 'Sequential' })"
Write-Host "  Test File Size       : $TestFileSize"
Write-Host "  Duration             : $DurationSec seconds"
Write-Host "  Mode                 : $(if ($Continuous) { 'CONTINUOUS (Ctrl+C to stop)' } else { "Iterations: $Iterations" })"
Write-Host "====================================================================" -ForegroundColor Cyan
Write-Host ""

# --- MAIN LOOP ---
$SuccessCount = 0
$FailureCount = 0
$TotalElapsedSec = 0
$i = 0

if ($Continuous) {
    Write-Host "Starting continuous stress test mode..." -ForegroundColor Green
    Write-Host "Press Ctrl+C to stop the script" -ForegroundColor Yellow
    Write-Host ""
}

try {
    while ($Continuous -or ($i -lt $Iterations)) {
        $i++

        if ($Continuous) {
            Write-Host "[$i] Starting iteration..." -ForegroundColor Cyan
        } else {
            Write-Host "[$($i)/$($Iterations)] Starting iteration..." -ForegroundColor Cyan
        }

        Add-Content $LogFilePath "$(Get-Date -Format u) [Iteration $i] run start"

        # Build command arguments (note: -r must come before target file)
        $Arguments = @(
            "-t$Threads",
            "-o$OutstandingIOs",
            "-b$BlockSize",
            "-w$WritePercentage",
            "-d$DurationSec",
            "-Sh",      # Show latency histogram
            "-Zr",      # Zero write buffers (randomize)
            "-L",       # Measure latency
            "-c$TestFileSize"
        )

        if ($Random) {
            $Arguments += "-r"  # Random I/O pattern (must come before target file)
        }

        $Arguments += $TestFilePath

        # Run DiskSpd
        try {
            $StartTime = Get-Date
            & $DiskSpdExePath $Arguments *>> $LogFilePath
            $EndTime = Get-Date
            $ElapsedSec = ($EndTime - $StartTime).TotalSeconds
            $TotalElapsedSec += $ElapsedSec

            if ($LASTEXITCODE -eq 0) {
                if ($Continuous) {
                    Write-Host "[$i] Completed successfully in $([math]::Round($ElapsedSec, 2))s" -ForegroundColor Green
                } else {
                    Write-Host "[$($i)/$($Iterations)] Completed successfully in $([math]::Round($ElapsedSec, 2))s" -ForegroundColor Green
                }
                Add-Content $LogFilePath "$(Get-Date -Format u) [Iteration $i] run end (SUCCESS, elapsed: $([math]::Round($ElapsedSec, 2))s)"
                $SuccessCount++
            } else {
                if ($Continuous) {
                    Write-Host "[$i] Completed with exit code: $LASTEXITCODE in $([math]::Round($ElapsedSec, 2))s" -ForegroundColor Yellow
                } else {
                    Write-Host "[$($i)/$($Iterations)] Completed with exit code: $LASTEXITCODE in $([math]::Round($ElapsedSec, 2))s" -ForegroundColor Yellow
                }
                Add-Content $LogFilePath "$(Get-Date -Format u) [Iteration $i] run end (EXIT CODE: $LASTEXITCODE, elapsed: $([math]::Round($ElapsedSec, 2))s)"
                $FailureCount++
            }
        } catch {
            if ($Continuous) {
                Write-Host "[$i] Error running DiskSpd: $_" -ForegroundColor Red
            } else {
                Write-Host "[$($i)/$($Iterations)] Error running DiskSpd: $_" -ForegroundColor Red
            }
            Add-Content $LogFilePath "$(Get-Date -Format u) [Iteration $i] Error: $_"
            $FailureCount++
        }

        # Sleep between iterations
        if ($Continuous) {
            Write-Host "Waiting $SleepBetweenIterations second(s) before next iteration (Press Ctrl+C to stop)..." -ForegroundColor Yellow
        } else {
            if ($i -lt $Iterations) {
                Write-Host "Waiting $SleepBetweenIterations second(s) before next iteration..." -ForegroundColor Yellow
            }
        }

        Start-Sleep -Seconds $SleepBetweenIterations
    }
} finally {
    # --- SUMMARY --- (always runs: normal completion or Ctrl+C unwind)
    Write-Host ""
    Write-Host "================ Execution Summary ================" -ForegroundColor Cyan
    if ($Continuous) {
        Write-Host "  Mode             : Continuous (stopped by user)"
    } else {
        Write-Host "  Total Iterations : $Iterations"
    }
    Write-Host "  Completed Runs   : $i"
    Write-Host "  Successful       : $SuccessCount" -ForegroundColor Green
    Write-Host "  Failed           : $FailureCount" -ForegroundColor $(if ($FailureCount -gt 0) { "Red" } else { "Green" })
    Write-Host "  Total Time       : $([math]::Round($TotalElapsedSec, 2)) seconds"
    Write-Host "  Log File         : $LogFilePath"
    Write-Host "=================================================" -ForegroundColor Cyan
    Write-Host ""
}

# Exit with appropriate code
if ($FailureCount -gt 0) {
    exit 1
} else {
    exit 0
}
