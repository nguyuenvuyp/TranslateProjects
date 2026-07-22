$ErrorActionPreference = "Stop"

function Invoke-Check {
    param(
        [Parameter(Mandatory = $true)][string]$Name,
        [Parameter(Mandatory = $true)][scriptblock]$Command
    )

    Write-Host "[$Name]"
    & $Command
    if ($LASTEXITCODE -ne 0) {
        throw "$Name failed with exit code $LASTEXITCODE"
    }
}

if (-not (Test-Path ".\.venv\Scripts\python.exe")) {
    throw "Virtual environment is missing. Create .venv and install requirements.txt first."
}

Invoke-Check "Compile" {
    .\.venv\Scripts\python.exe -m compileall -q book_translator tests
}

Invoke-Check "Tests" {
    .\.venv\Scripts\python.exe -m pytest -q
}

Invoke-Check "Translation eval" {
    .\.venv\Scripts\python.exe -m book_translator eval
}

if (Test-Path ".\evals\rag_retrieval.json") {
Invoke-Check "RAG retrieval eval" {
        .\.venv\Scripts\python.exe -m book_translator.rag_evaluation
    }
}

Invoke-Check "ML segment classifier eval" {
    .\.venv\Scripts\python.exe -m book_translator.ml_segment_classifier
}

Invoke-Check "Offline platform demo" {
    .\.venv\Scripts\python.exe -m book_translator.platform_demo
}

Invoke-Check "Artifact key rotation drill" {
    .\.venv\Scripts\python.exe -m book_translator.key_rotation_drill `
        --report .\outputs\key-rotation-drill-report.json
}

$DockerCommand = Get-Command docker -ErrorAction SilentlyContinue
if (-not $DockerCommand) {
    $DockerDesktopCli = "C:\Program Files\Docker\Docker\resources\bin\docker.exe"
    if (Test-Path $DockerDesktopCli) {
        $DockerCommand = $DockerDesktopCli
    }
}

if ($DockerCommand) {
    Invoke-Check "Docker Compose core config" {
        & $DockerCommand compose config --quiet
    }
    Invoke-Check "Docker Compose identity config" {
        & $DockerCommand compose -f compose.yaml -f compose.identity.yaml --profile identity config --quiet
    }
    Invoke-Check "Docker Compose observability config" {
        & $DockerCommand compose -f compose.yaml -f compose.observability.yaml --profile observability config --quiet
    }
    Invoke-Check "Docker Compose security config" {
        & $DockerCommand compose -f compose.yaml -f compose.security.yaml --profile security config --quiet
    }
} else {
    Write-Warning "Docker is unavailable; container build/runtime was not verified."
}

Write-Host "All available verification gates passed."
