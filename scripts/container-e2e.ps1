$ErrorActionPreference = "Stop"

$DockerCommand = Get-Command docker -ErrorAction SilentlyContinue
$Docker = if ($DockerCommand) {
    $DockerCommand.Source
} else {
    "C:\Program Files\Docker\Docker\resources\bin\docker.exe"
}
if (-not (Test-Path $Docker)) {
    throw "Docker CLI is unavailable."
}

& $Docker compose stop worker
try {
    & $Docker compose exec -T api python -m book_translator.container_e2e
    if ($LASTEXITCODE -ne 0) {
        throw "Container E2E failed with exit code $LASTEXITCODE"
    }
}
finally {
    & $Docker compose start worker
}
