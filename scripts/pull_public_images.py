from __future__ import annotations

import sys

import docker


IMAGES = (
    ("python", "3.12-slim"),
    ("pgvector/pgvector", "pg16"),
    ("redis", "7-alpine"),
    ("minio/minio", "RELEASE.2025-04-22T22-12-26Z"),
    ("minio/mc", "RELEASE.2025-04-16T18-13-26Z"),
    ("postgres", "16-alpine"),
    ("quay.io/keycloak/keycloak", "26.2"),
    ("otel/opentelemetry-collector-contrib", "0.123.0"),
    ("jaegertracing/all-in-one", "1.68.0"),
    ("prom/prometheus", "v3.3.0"),
    ("grafana/grafana", "11.6.1"),
    ("clamav/clamav", "1.4"),
)


def main() -> None:
    if sys.platform != "win32":
        raise RuntimeError("This helper targets Docker Desktop's Windows named pipe.")
    client = docker.APIClient(
        base_url="npipe:////./pipe/docker_engine", version="auto", timeout=900
    )
    for repository, tag in IMAGES:
        name = f"{repository}:{tag}"
        print(f"PULL_START {name}", flush=True)
        for event in client.pull(
            repository, tag=tag, stream=True, decode=True, auth_config={}
        ):
            if event.get("error"):
                raise RuntimeError(f"{name}: {event['error']}")
        print(f"PULL_OK {name}", flush=True)


if __name__ == "__main__":
    main()
