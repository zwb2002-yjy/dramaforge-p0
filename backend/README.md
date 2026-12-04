# DramaForge backend

FastAPI API, domain services, Arq workers and Alembic migrations for DramaForge.
The backend owns the canonical creation facts and the single production runtime;
the Director runtime orchestrates turns without owning media.

## Container Runtime

The supported service runtime is the repository Docker Compose stack. The
first release has no biometric embedding or face-similarity runtime. Character
identity evidence is built from Canonical reference binding, the effective
Provider request, immutable Artifacts, sampled video frames and audited human
trial review.

```powershell
cd ..
docker compose -f docker-compose.yml -f docker-compose.build.yml up -d --build
```

## Development dependencies

No host Python environment is required. The backend dependencies and all
backend checks are installed and executed by the repository quality image:

```powershell
cd ..
powershell -NoProfile -ExecutionPolicy Bypass -File .\scripts\run_quality_in_docker.ps1
```

## Run the application

```powershell
cd ..
docker compose -f docker-compose.yml -f docker-compose.dev.yml up -d
```

Open `http://127.0.0.1:8080`. The API listens on container-only port 8000 and
is not published as a separate host application entry. For backend-only
diagnostics, run Uvicorn inside the API container on its existing port 8000.

## Run workers

The Compose `worker` service supervises the outbox dispatcher and the default, director and heavy Arq queues. Inspect the process group with `docker compose logs worker`. Its health check verifies that each process is ready for the current admission mode.

The API prepares the PostgreSQL schema and model catalog before opening its listener. API and worker use the application database. LiteLLM owns a separate database in the same PostgreSQL instance.

## Quality

See the [development checks](../README.md#开发与验证) for the locked container toolchain. Alembic defines the schema and the API exports the OpenAPI contract.
