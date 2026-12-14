$ErrorActionPreference = 'Stop'
$projectRoot = Split-Path -Parent $MyInvocation.MyCommand.Path
Set-Location -LiteralPath $projectRoot

$pythonVersion = '3.14.11'
$pythonInstallRoot = Join-Path $env:LOCALAPPDATA 'MT-Code-X\Python314'
$installerPath = Join-Path $env:TEMP "python-$pythonVersion-installer.exe"
$venvPath = Join-Path $projectRoot '.venv'
$venvPython = Join-Path $venvPath 'Scripts\python.exe'
$requirementsPath = Join-Path $projectRoot 'requirements.txt'
$markerPath = Join-Path $venvPath '.mt-code-x-requirements.sha256'

function Test-PythonVersion {
    param([string]$Exe, [string[]]$PrefixArgs = @())
    try {
        $versionText = & $Exe @PrefixArgs -c "import sys; print('%d.%d.%d' % sys.version_info[:3])" 2>$null
        if ($LASTEXITCODE -ne 0) { return $false }
        $parsed = [version]($versionText | Select-Object -Last 1)
        return ($parsed -ge [version]'3.10' -and $parsed -lt [version]'4.0')
    } catch {
        return $false
    }
}

function Find-Python {
    $launcher = Get-Command 'py.exe' -ErrorAction SilentlyContinue
    if ($launcher) {
        foreach ($minor in @(14, 13, 12, 11, 10)) {
            $versionArg = "-3.$minor"
            if (Test-PythonVersion -Exe $launcher.Source -PrefixArgs @($versionArg)) {
                return @{ Exe = $launcher.Source; PrefixArgs = @($versionArg) }
            }
        }
        if (Test-PythonVersion -Exe $launcher.Source -PrefixArgs @('-3')) {
            return @{ Exe = $launcher.Source; PrefixArgs = @('-3') }
        }
    }

    $pythonCommand = Get-Command 'python.exe' -ErrorAction SilentlyContinue
    if ($pythonCommand -and (Test-PythonVersion -Exe $pythonCommand.Source)) {
        return @{ Exe = $pythonCommand.Source; PrefixArgs = @() }
    }

    $localCandidates = @(
        (Join-Path $env:LOCALAPPDATA 'Programs\Python\Python314\python.exe'),
        (Join-Path $env:LOCALAPPDATA 'Programs\Python\Python313\python.exe'),
        (Join-Path $env:LOCALAPPDATA 'Programs\Python\Python312\python.exe'),
        (Join-Path $env:LOCALAPPDATA 'MT-Code-X\Python314\python.exe')
    )
    foreach ($candidate in $localCandidates) {
        if ((Test-Path -LiteralPath $candidate) -and (Test-PythonVersion -Exe $candidate)) {
            return @{ Exe = $candidate; PrefixArgs = @() }
        }
    }
    return $null
}

$python = Find-Python
if (-not $python) {
    Write-Host 'No Python 3.10+ found. Installing Python 3.14.11 for this Windows user...'
    $osArch = [System.Runtime.InteropServices.RuntimeInformation]::OSArchitecture.ToString()
    if ($osArch -eq 'Arm64') {
        $pythonInstallerName = "python-$pythonVersion-arm64.exe"
    } elseif ([Environment]::Is64BitOperatingSystem) {
        $pythonInstallerName = "python-$pythonVersion-amd64.exe"
    } else {
        $pythonInstallerName = "python-$pythonVersion.exe"
    }
    $pythonInstallerUrl = "https://www.python.org/ftp/python/$pythonVersion/$pythonInstallerName"

    try {
        Invoke-WebRequest -Uri $pythonInstallerUrl -OutFile $installerPath -UseBasicParsing
        $installerArgs = @('/quiet', 'InstallAllUsers=0', "TargetDir=`"$pythonInstallRoot`"", 'Include_launcher=0', 'Include_test=0', 'Include_pip=1', 'PrependPath=0', 'Shortcuts=0')
        $installResult = Start-Process -FilePath $installerPath -ArgumentList $installerArgs -Wait -PassThru -WindowStyle Hidden
        if ($installResult.ExitCode -ne 0) {
            throw "Python setup exited with code $($installResult.ExitCode)."
        }
    } catch {
        Write-Host "Automatic Python installation failed: $($_.Exception.Message)" -ForegroundColor Red
        Write-Host 'Check the internet connection and try again. Python is downloaded only from python.org.' -ForegroundColor Yellow
        exit 1
    } finally {
        if (Test-Path -LiteralPath $installerPath) {
            Remove-Item -LiteralPath $installerPath -Force -ErrorAction SilentlyContinue
        }
    }

    $installedPython = Join-Path $pythonInstallRoot 'python.exe'
    if (-not (Test-Path -LiteralPath $installedPython) -or -not (Test-PythonVersion -Exe $installedPython)) {
        Write-Host 'Python installation completed, but its executable was not found.' -ForegroundColor Red
        exit 1
    }
    $python = @{ Exe = $installedPython; PrefixArgs = @() }
}

$pythonArgs = @($python.PrefixArgs)
$pythonVersionText = & $python.Exe @pythonArgs -c "import sys; print(sys.version.split()[0])"
Write-Host "Using Python $pythonVersionText"

if (-not (Test-Path -LiteralPath $requirementsPath)) {
    Write-Host 'requirements.txt is missing from this folder.' -ForegroundColor Red
    exit 1
}

if (-not (Test-Path -LiteralPath $venvPython)) {
    Write-Host 'Creating the project-local Python environment...'
    & $python.Exe @pythonArgs -m venv $venvPath
    if ($LASTEXITCODE -ne 0 -or -not (Test-Path -LiteralPath $venvPython)) {
        Write-Host 'Could not create .venv. Extract the project to a writable folder and run start.bat again.' -ForegroundColor Red
        exit 1
    }
}

$requirementsHash = (Get-FileHash -LiteralPath $requirementsPath -Algorithm SHA256).Hash
$installedHash = if (Test-Path -LiteralPath $markerPath) { (Get-Content -LiteralPath $markerPath -Raw).Trim() } else { '' }
$dependencyCheck = & $venvPython -c "import importlib.util,sys; sys.exit(0 if all(importlib.util.find_spec(name) is not None for name in ('flask','flask_cors','pandas','openpyxl')) else 1)"
$dependenciesPresent = ($LASTEXITCODE -eq 0)
if ($installedHash -ne $requirementsHash -or -not $dependenciesPresent) {
    Write-Host 'Installing MT-Code-X Python dependencies (Flask, Flask-CORS, pandas, openpyxl)...'
    & $venvPython -m pip install --disable-pip-version-check --upgrade pip
    if ($LASTEXITCODE -ne 0) {
        Write-Host 'Could not prepare pip. Check internet access and retry.' -ForegroundColor Red
        exit 1
    }
    & $venvPython -m pip install --disable-pip-version-check -r $requirementsPath
    if ($LASTEXITCODE -ne 0) {
        Write-Host 'Dependency installation failed. Check internet access and retry.' -ForegroundColor Red
        exit 1
    }
    Set-Content -LiteralPath $markerPath -Value $requirementsHash -Encoding ascii
} else {
    Write-Host 'Python dependencies are already installed.'
}

Write-Host 'Setup complete.'
exit 0
