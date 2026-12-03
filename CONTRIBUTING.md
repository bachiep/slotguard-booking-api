# Contributing

Thank you for contributing to **SlotGuard Booking API**.

## Development Setup

```bash
# Prerequisites: Python 3.13+, Docker (optional for PostgreSQL/Redis smoke tests)
git clone https://github.com/bachiep/slotguard-booking-api.git
cd slotguard-booking-api
python -m venv .venv
source .venv/bin/activate            # Windows PowerShell: .\.venv\Scripts\Activate.ps1
pip install -e ".[dev]"
cp .env.example .env
alembic upgrade head
pytest -v                            # runs standalone on SQLite WAL with >=80% coverage gate
```

## Workflow

1. **Open an Issue** describing the bug or enhancement.
2. **Create a branch** from `main`: `feat/issue-<n>-<slug>` or `fix/issue-<n>-<slug>`.
3. **Add tests** covering normal behavior, validation errors, and concurrency/webhook edge cases.
4. **Follow Conventional Commits**: `feat(booking): add recurring slot support (#8)`.
5. **Verify locally** before pushing: `ruff check . && ruff format --check . && pytest -v`.
6. **Open a Pull Request** referencing the issue: `Closes #<n>`.

## Code Standards

- Python 3.13, async FastAPI handlers, Async SQLAlchemy 2.0 (`async_sessionmaker`).
- Ruff linter and formatter with zero warnings.
- Minimum `80%` test coverage enforced automatically in `pyproject.toml` (`--cov-fail-under=80`).
- New schema changes must include an Alembic migration (`alembic/versions/`).

## Docker Smoke Tests

```bash
cp .env.example .env
docker compose up -d --build
python3 benchmarks/run_load_benchmark.py --base-url http://127.0.0.1:8102
docker compose down -v
```
