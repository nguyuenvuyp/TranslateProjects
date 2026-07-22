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

$RestoreDatabase = "document_ai_restore_drill"
& $Docker compose exec -T postgres dropdb --if-exists -U document_ai $RestoreDatabase
try {
    & $Docker compose exec -T postgres pg_dump -U document_ai -d document_ai -Fc -f /tmp/document_ai.dump
    & $Docker compose exec -T postgres createdb -U document_ai $RestoreDatabase
    & $Docker compose exec -T postgres pg_restore -U document_ai -d $RestoreDatabase /tmp/document_ai.dump

    $SourceCount = & $Docker compose exec -T postgres psql -U document_ai -d document_ai -Atc "SELECT count(*) FROM translation_jobs"
    $RestoredCount = & $Docker compose exec -T postgres psql -U document_ai -d $RestoreDatabase -Atc "SELECT count(*) FROM translation_jobs"
    $RestoredHead = & $Docker compose exec -T postgres psql -U document_ai -d $RestoreDatabase -Atc "SELECT version_num FROM alembic_version"
    if ($SourceCount.Trim() -ne $RestoredCount.Trim()) {
        throw "PostgreSQL restore count mismatch: source=$SourceCount restored=$RestoredCount"
    }
    if ($RestoredHead.Trim() -ne "0003_tenant_storage_and_chat") {
        throw "PostgreSQL restore has unexpected Alembic head: $RestoredHead"
    }
    Write-Host "PostgreSQL restore verified: jobs=$($RestoredCount.Trim()), head=$($RestoredHead.Trim())"

    & $Docker compose exec -T api python -m book_translator.object_storage_drill
    if ($LASTEXITCODE -ne 0) {
        throw "Object-storage backup drill failed."
    }
}
finally {
    & $Docker compose exec -T postgres dropdb --if-exists -U document_ai $RestoreDatabase
    & $Docker compose exec -T postgres rm -f /tmp/document_ai.dump
}
