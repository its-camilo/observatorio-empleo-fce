# Observatorio de Empleo FCE

[Español](README.es.md)

Web application of the Computing Unit of the Faculty of Economic Sciences (UIFCE), Universidad Nacional de Colombia, for the Knowledge Management technology observatory. It collects job and internship postings for Business Administration, Public Accounting and Economics, detects the software they ask for using an editable catalog, classifies them by degree program, removes duplicates and produces a clean dataset for Power BI, with rankings per program and comparisons between cut-offs and semesters.

## Features

- Scrapers per source: LinkedIn, Indeed (via jobspy) and Computrabajo, plus a courses scraper.
- Processing pipeline: cleaning, deduplication, software detection, program classification, skills.
- Rankings and cut-off comparison, CSV/Excel export, and tables/queries for Power BI (`powerbi/`).
- React web front end and FastAPI backend, with Google sign-in and an admin role.
- Remote MCP server at `/mcp`: public read-only tools; admin tools (such as launching a run) need a personal token.
- Runs execute in GitHub Actions (`corrida.yml`), or from a computer through the CLI. They can be resumed with the same `run_id`.
- Manual maintenance workflow (`mantenimiento.yml`): migrations, seed data, backfills and rule-based purge (preview by default).

## Stack

Python 3.11+ (FastAPI, SQLAlchemy/Alembic, pytest), React + Vite + TypeScript + Tailwind, Postgres (SQLite for local tests), Docker Compose, Vercel, GitHub Actions.

## Run locally

Requires Python 3.11+ and Node 20+.

```bash
python -m venv .venv && source .venv/bin/activate
pip install -r requirements-dev.txt
cp .env.example .env     # set JWT_SECRET; AUTH_DEV_MODE=true skips Google sign-in for tests
python -m observatorio.run migrar
python -m observatorio.run semilla
uvicorn observatorio.api.main:app --reload --port 8000
cd web && npm install && npm run dev      # http://localhost:5173
pytest
```

Run a collection from a computer:

```bash
python -m observatorio.run --semestre 2026-II --corte inicio --prueba   # small test run
python -m observatorio.run --semestre 2026-II --corte inicio            # full run (hours)
python -m observatorio.run exportar --semestre 2026-II --corte inicio --salida observatorio.xlsx
```

Self-hosted: `docker compose up -d --build` (Postgres + app on port 8000).

## Configuration

Copy `.env.example` to `.env` and never commit it. Main variables: `DATABASE_URL`, `JWT_SECRET`, `GOOGLE_CLIENT_ID`, `GITHUB_TOKEN` (fine-grained, Actions read/write), `GITHUB_REPO`. Optional: `PROXIES`, `ADMINS_INICIALES`, `CSV_TOKEN`, `MCP_LIMITE_POR_MINUTO`. See [README.es.md](README.es.md) for the full table, GitHub Actions secrets and Vercel setup.

## Structure

- `observatorio/`: Python package (`scraper/`, `pipeline/`, `db/`, `api/`, `analisis.py`, `exportar.py`, `mcp_servidor.py`, `run.py`).
- `api/index.py`: Vercel entry point. `web/`: front end. `alembic/`: migrations.
- `.github/workflows/`: `corrida.yml`, `mantenimiento.yml`, `pruebas.yml`.
- `powerbi/`, `tests/`, `scripts/`, `docs/`.

Docs: [user manual](docs/manual-usuario.md), [technical documentation](docs/documentacion-tecnica.md), [Power BI guide](powerbi/README.md) (all in Spanish).

## License

MIT (see `LICENSE`). Data: public job posting information only; no personal data or salaries are stored.
