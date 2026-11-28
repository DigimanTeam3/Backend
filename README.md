# DigiMan Team 3 Backend

FastAPI and Supabase backend for discovering Seoul events, finding companions, and collecting experience cards after completing missions.

- [Backend documentation](https://digimanteam3.github.io/Backend/)
- [API contract and frontend alignment](https://github.com/DigimanTeam3/Backend/issues/3)
- [Frontend repository](https://github.com/DigimanTeam3/Frontend)

## Local development

Provision a development Supabase project and apply the SQL migrations in order from `supabase/migrations/`. Copy `.env.example` to `.env` and supply the development credentials locally. Use Python 3.12 and uv.

```sh
uv sync --locked --extra dev
uv run uvicorn app.main:app --reload
uv run pytest -q
```

FastAPI serves OpenAPI at `/api/openapi.json` and Swagger UI at `/api/docs`. Check `/api/health` and `/api/health/db` during integration.

## Working branches

Open PRs against `main`, the current Supabase/FastAPI baseline. `develop` is an initial scaffold and `feature/backend_1` contains pre-Supabase history. Use the current SQL migrations and API contract for new work.
