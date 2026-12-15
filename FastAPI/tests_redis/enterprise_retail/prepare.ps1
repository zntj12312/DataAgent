# Execute from the FastAPI checkout. This procedure cannot start a paid model.
param(
    [string]$Runtime = "$env:USERPROFILE\.cache\codex-runtimes\codex-primary-runtime\dependencies",
    [switch]$Http
)
$ErrorActionPreference = 'Stop'
$root = (Resolve-Path "$PSScriptRoot\..\..").Path
$python = Join-Path $Runtime 'python/python.exe'
$node = Join-Path $Runtime 'node/bin/node.exe'
$source = Join-Path $root ('.dataagent\enterprise-' + [guid]::NewGuid().ToString('N').Substring(0,8))
$proof = Join-Path $source 'review'
$scriptFile = Join-Path $PSScriptRoot 'offline_check.py'
$image = 'sha256:1920b27077cface0930333c367e254306e15b5d9d88c21367cedd236fd00c088'
Write-Output $source
& $python -B -X utf8 "$PSScriptRoot/generate.py" --node $node $source
if ($LASTEXITCODE) { throw 'Generation failed' }
& $python -B -X utf8 "$PSScriptRoot/oracle.py" $source
if ($LASTEXITCODE) { throw 'Independent baseline failed' }
& $python -B -X utf8 "$PSScriptRoot/budget.py" "$root/../agent" | Set-Content "$proof/budget.json" -Encoding ascii
if ($LASTEXITCODE) { throw 'Ledger check failed' }
$dockerArguments = @(
    'run', '--rm', '--pull', 'never', '--network', 'none', '--user', '65534:65534',
    '--read-only', '--cap-drop', 'ALL', '--security-opt', 'no-new-privileges',
    '--pids-limit', '48', '--cpus', '1', '--memory', '768m',
    '--tmpfs', '/tmp:rw,noexec,nosuid,nodev,size=32m',
    '--env', 'OPENBLAS_NUM_THREADS=1', '--env', 'OMP_NUM_THREADS=1', '--env', 'HOME=/tmp',
    '--mount', "type=bind,src=$source/inputs,dst=/case/inputs,readonly",
    '--mount', "type=bind,src=$source/p1-parts,dst=/case/p1-parts,readonly",
    '--mount', "type=bind,src=$source/template,dst=/case/template,readonly",
    '--mount', "type=bind,src=$scriptFile,dst=/check.py,readonly",
    '--entrypoint', 'python3', $image, '-IB', '/check.py'
)
docker @dockerArguments 2> "$proof/aio.log" | Set-Content "$proof/aio.json" -Encoding ascii
if ($LASTEXITCODE) { throw 'Isolated parser or verification failed' }
if ($Http) {
    Push-Location -LiteralPath $root
    try {
        & .\.venv\Scripts\python.exe -X utf8 -B "$PSScriptRoot/intake.py" $source
        if ($LASTEXITCODE) { throw 'Offline HTTP test failed' }
    } finally {
        Pop-Location
    }
}
& $python -B -X utf8 "$PSScriptRoot/compare.py" $source
if ($LASTEXITCODE) { throw 'Baseline comparison failed' }
