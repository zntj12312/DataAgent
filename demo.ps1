#requires -Version 7.0
# Windows + Docker Desktop. This launcher can only select the offline profile.
[CmdletBinding()]
param([Parameter(Mandatory)][ValidateSet('Init','Config','Build','Gateway','Up','UI','Status','Down')][string]$Action)

$ErrorActionPreference = 'Stop'
$api = Join-Path $PSScriptRoot 'FastAPI'
$python = Join-Path $PSScriptRoot 'gateway/.runtime/venv/Scripts/python.exe'
$profilePath = Join-Path $api '.dataagent/showcase.env'
$redisDir = Join-Path $api '.dataagent/redis-showcase'
$compose = @('compose','-p','dataagent-showcase','--env-file',$profilePath,
    '--env-file',"$redisDir/compose.env",'--env-file',"$redisDir/broker.env",
    '-f','compose.yml','--profile','redis','--profile','queue')

function Invoke-DemoCommand {
    param([string]$Program, [string[]]$Arguments)
    & $Program @Arguments
    if ($LASTEXITCODE -ne 0) { throw "$Program failed ($LASTEXITCODE)." }
}

function New-DemoSecret {
    $bytes = [byte[]]::new(32)
    $rng = [Security.Cryptography.RandomNumberGenerator]::Create()
    try { $rng.GetBytes($bytes) } finally { $rng.Dispose() }
    return [BitConverter]::ToString($bytes).Replace('-','').ToLowerInvariant()
}

function Initialize-DemoProfile {
    if (-not (Test-Path -LiteralPath $redisDir)) {
        Invoke-DemoCommand $python @('-B', 'scripts/init_dataagent_redis.py', '--namespace', 'showcase')
    }
    foreach ($file in @('compose.env','broker.env','health-password','users.acl')) {
        if (-not (Test-Path -LiteralPath (Join-Path $redisDir $file))) {
            throw 'Incomplete Redis profile. Inspect the private profile before proceeding.'
        }
    }
    if (-not (Test-Path -LiteralPath $profilePath)) {
        $dbPassword = New-DemoSecret
        $content = @"
PROJECT_NAME=DataAgent
MYSQL_DATABASE=dataagent_demo
MYSQL_USER=dataagent_demo
MYSQL_PASSWORD=$dbPassword
MYSQL_ROOT_PASSWORD=$(New-DemoSecret)
CONTAINER_DATABASE_URL=mysql+pymysql://dataagent_demo:$dbPassword@db:3306/dataagent_demo?charset=utf8mb4
FIRST_SUPERUSER=admin@example.com
FIRST_SUPERUSER_PASSWORD=$(New-DemoSecret)
SECRET_KEY=$(New-DemoSecret)
DEERFLOW_INTERNAL_TOKEN=$(New-DemoSecret)
DEERFLOW_ENDPOINT=http://host.docker.internal:18088
BACKEND_HOST_PORT=18005
FRONTEND_HOST=http://127.0.0.1:5173
ANALYSIS_AGENT=deerflow
ANALYSIS_EXECUTION=celery
ANALYSIS_WORKER_SLOTS=1
ANALYSIS_EXECUTION_LIMIT=2
ANALYSIS_USER_EXECUTION_LIMIT=1
WORKFLOWS_ENABLED=true
CLEANING_ENABLED=true
ANALYSIS_WORKFLOWS_ENABLED=true
REPORT_WORKFLOWS_ENABLED=true
PROGRESS_STREAM_ENABLED=true
WORKER_DATASET_MODE=rw
P3_TOKEN_BUDGET=0
"@
        $file = [IO.File]::Open($profilePath,[IO.FileMode]::CreateNew,[IO.FileAccess]::Write)
        try { $encoded = [Text.Encoding]::UTF8.GetBytes($content); $file.Write($encoded,0,$encoded.Length) } finally { $file.Dispose() }
    }
}

$oldToken = $env:DATAAGENT_P4_TOKEN
$oldUrl = $env:VITE_API_URL
Push-Location $api
try {
    switch ($Action) {
        'Init' {
            if (-not (Test-Path -LiteralPath $python)) { throw 'Run gateway/run-gateway.ps1 -Mode Setup first.' }
            Initialize-DemoProfile
            Write-Host 'Local profiles ready. No service started.'
        }
        'Config' { Invoke-DemoCommand docker ($compose + @('config','--quiet')) }
        'Build' {
            $layers = @('documents','cleaning','analysis','reporting')
            foreach ($stage in 1..$layers.Count) {
                $layer = $layers[$stage - 1]
                $tag = "dataagent-showcase-p${stage}:local"
                $buildArgs = @('--context','desktop-linux','build','-t',$tag,'-f',"../agent/$layer/Dockerfile.aio")
                if ($stage -gt 1) {
                    $prior = $stage - 1
                    $buildArgs += @('--build-arg', "P${prior}_IMAGE=dataagent-showcase-p${prior}:local")
                }
                Invoke-DemoCommand docker ($buildArgs + @('../agent'))
            }
            Invoke-DemoCommand docker (@('--context','desktop-linux') + $compose + @('build','backend'))
            Invoke-DemoCommand bun @('install','--frozen-lockfile')
        }
        'Gateway' {
            $tokenLine = @(Get-Content -LiteralPath $profilePath | Where-Object { $_ -match '^DEERFLOW_INTERNAL_TOKEN=[a-f0-9]{64}$' })
            if ($tokenLine.Count -ne 1) { throw 'Missing or invalid local Gateway token.' }
            $env:DATAAGENT_P4_TOKEN = $tokenLine[0].Split('=')[1]
            Set-Location -LiteralPath (Join-Path $PSScriptRoot 'agent')
            Invoke-DemoCommand $python @('-B','-m','reporting.launch','--repo','../DeerFlow','--state','p4-showcase',
                '--port','18088','--model','offline','--enable-executor','--workspace-cli','--image','dataagent-showcase-p4:local')
        }
        'Up' {
            Invoke-DemoCommand docker (@('--context','desktop-linux') + $compose + @('up','-d','--wait','redis'))
            Invoke-DemoCommand docker (@('--context','desktop-linux') + $compose + @('up','-d','--wait','--scale','worker=2','backend','publisher','worker'))
        }
        'UI' {
            $env:VITE_API_URL = 'http://127.0.0.1:18005'
            Invoke-DemoCommand bun @('run','--filter','frontend','build')
            Invoke-DemoCommand bun @('run','--filter','frontend','preview','--host','127.0.0.1','--port','5173','--strictPort')
        }
        'Status' {
            Invoke-DemoCommand docker (@('--context','desktop-linux') + $compose + @('ps'))
            Invoke-RestMethod 'http://127.0.0.1:18005/api/v1/utils/readiness/'
        }
        'Down' { Invoke-DemoCommand docker (@('--context','desktop-linux') + $compose + @('down')) }
    }
} finally {
    $env:DATAAGENT_P4_TOKEN = $oldToken
    $env:VITE_API_URL = $oldUrl
    Pop-Location
}
