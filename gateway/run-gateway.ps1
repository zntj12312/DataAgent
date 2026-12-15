[CmdletBinding()]
param(
    [Parameter(Mandatory)]
    [ValidateSet('Setup', 'Serve', 'Verify')]
    [string] $Mode,
    [string] $Repo = (Join-Path $PSScriptRoot "..\DeerFlow"),
    [ValidateSet('local', 'aio')]
    [string] $Sandbox = 'local',
    [ValidateSet('volcengine', 'ghcr')]
    [string] $AioRegistry = 'ghcr',
    [ValidateRange(1024, 65535)]
    [int] $Port = 18081
)

$ErrorActionPreference = 'Stop'
$repoRoot = (Resolve-Path -LiteralPath $Repo).Path
$backend = Join-Path $repoRoot 'backend'
$runtime = Join-Path $PSScriptRoot '.runtime'
$revision = git -C $repoRoot rev-parse HEAD
if ($LASTEXITCODE -ne 0 -or $revision -ne '58fc5bd5b8e6ea46538e9481ba06ca2a46e14e2a') {
    throw 'gateway requires the pinned DeerFlow v2.2.0 checkout.'
}
$lockHash = (Get-FileHash -LiteralPath (Join-Path $backend 'uv.lock') -Algorithm SHA256).Hash
if ($lockHash -ne '94BF2C5C0D136D8632775F899B65AFA8992D68117771EE70DC61CFAEBE9E4EB5') {
    throw 'The DeerFlow lockfile does not match the gateway baseline.'
}

$venv = Join-Path $runtime 'venv'
if ($Mode -eq 'Setup') {
    $oldCache = $env:UV_CACHE_DIR
    $oldPython = $env:UV_PYTHON_INSTALL_DIR
    $oldVenv = $env:UV_PROJECT_ENVIRONMENT
    $oldPreference = $env:UV_PYTHON_PREFERENCE
    try {
        $env:UV_CACHE_DIR = Join-Path $runtime 'uv-cache'
        $env:UV_PYTHON_INSTALL_DIR = Join-Path $runtime 'python'
        $env:UV_PROJECT_ENVIRONMENT = $venv
        $env:UV_PYTHON_PREFERENCE = 'only-managed'
        uv python install 3.12.14 --no-bin
        if ($LASTEXITCODE -ne 0) { throw 'Python 3.12.14 install failed.' }
        uv sync --project $backend --python 3.12.14 --locked --no-default-groups
        if ($LASTEXITCODE -ne 0) { throw 'Locked dependency sync failed.' }
    }
    finally {
        $env:UV_CACHE_DIR = $oldCache
        $env:UV_PYTHON_INSTALL_DIR = $oldPython
        $env:UV_PROJECT_ENVIRONMENT = $oldVenv
        $env:UV_PYTHON_PREFERENCE = $oldPreference
    }
    return
}

$python = Join-Path $venv 'Scripts/python.exe'
if (!(Test-Path -LiteralPath $python -PathType Leaf)) { throw 'Run -Mode Setup first.' }
& $python -B -E -s -X utf8 (Join-Path $PSScriptRoot 'gateway_server.py') $Mode.ToLowerInvariant() --repo $repoRoot --port $Port --sandbox $Sandbox --aio-registry $AioRegistry
if ($LASTEXITCODE -ne 0) { throw "gateway $Mode failed (exit $LASTEXITCODE)." }
