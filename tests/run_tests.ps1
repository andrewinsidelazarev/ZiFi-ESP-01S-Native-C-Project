$ErrorActionPreference = 'Stop'

# Скрипт собирает только независимые от Arduino части обычным MSVC, запускает
# полученный EXE, затем проверяет сетевой updater на локальном fake-сервере.
$project = Split-Path -Parent $PSScriptRoot
$vswhere = 'C:\Program Files (x86)\Microsoft Visual Studio\Installer\vswhere.exe'
if (-not (Test-Path -LiteralPath $vswhere)) {
    throw 'vswhere.exe from Visual Studio Build Tools was not found'
}
$visualStudio = & $vswhere -latest -products * `
    -requires Microsoft.VisualStudio.Component.VC.Tools.x86.x64 `
    -property installationPath
if (-not $visualStudio) {
    throw 'Visual Studio Build Tools C++ workload was not found'
}
$vcvars = Join-Path $visualStudio 'VC\Auxiliary\Build\vcvars64.bat'
$build = Join-Path $project '.test-build'
New-Item -ItemType Directory -Force -Path $build | Out-Null

Push-Location $project
try {
    $compile = '"' + $vcvars + '" >nul && ' +
        'cl.exe /nologo /std:c++17 /EHsc /utf-8 /W4 /Iinclude ' +
        'tests\test_core.cpp src\protocol.cpp src\config.cpp ' +
        '/Fo.test-build\ /Fe:.test-build\test_core.exe && .test-build\test_core.exe'
    & cmd.exe /d /c $compile
    if ($LASTEXITCODE -ne 0) {
        throw "C++ host test failed with exit code $LASTEXITCODE"
    }

    python -m unittest discover -s tests -p 'test_*.py' -v
    if ($LASTEXITCODE -ne 0) {
        throw "Python test failed with exit code $LASTEXITCODE"
    }
} finally {
    Pop-Location
}
