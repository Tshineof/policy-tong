<#
.SYNOPSIS
  Policy Tong (政策通) I1 unified task runner for Windows PowerShell.
.USAGE
  .\tasks.ps1 setup
  .\tasks.ps1 migrate
  .\tasks.ps1 seed-demo
  .\tasks.ps1 dev
  .\tasks.ps1 check
  .\tasks.ps1 eval-fixture
  .\tasks.ps1 test-e2e
#>
param(
    [Parameter(Mandatory=$true)]
    [ValidateSet("setup", "migrate", "seed-demo", "seed-unpublished", "dev", "check", "eval-fixture", "benchmark", "test-e2e", "export-openapi")]
    [string]$Task
)

$ErrorActionPreference = "Stop"
$Root = Split-Path -Parent $MyInvocation.MyCommand.Path

switch ($Task) {
    "setup" {
        Write-Host "==> Installing Python backend dependencies via uv..."
        Push-Location "$Root\server"
        uv sync --extra dev
        Pop-Location
        Write-Host "==> Installing frontend dependencies via pnpm..."
        Push-Location "$Root\web"
        pnpm install
        Pop-Location
    }
    "migrate" {
        Push-Location "$Root\server"
        uv run alembic upgrade head
        Pop-Location
    }
    "seed-demo" {
        Push-Location "$Root\server"
        uv run python -m app.seeds --mode published_all
        Pop-Location
    }
    "seed-unpublished" {
        Push-Location "$Root\server"
        uv run python -m app.seeds --mode unpublished_s1
        Pop-Location
    }
    "export-openapi" {
        Push-Location "$Root\server"
        uv run python -m app.export_openapi
        Pop-Location
        Push-Location "$Root\web"
        pnpm run gen:api
        Pop-Location
    }
    "dev" {
        Write-Host "Start API, Worker, and Frontend in separate terminals:"
        Write-Host "  1) cd server && uv run python -m app.run_api"
        Write-Host "  2) cd server && uv run python -m app.jobs.worker"
        Write-Host "  3) cd web && pnpm run dev"
    }
    "check" {
        Write-Host "==> Backend static checks (ruff + mypy)..."
        Push-Location "$Root\server"
        uv run ruff check app tests
        uv run mypy app
        Pop-Location
        Write-Host "==> Frontend static checks & unit tests & production build..."
        Push-Location "$Root\web"
        pnpm run typecheck
        pnpm run lint
        pnpm run test
        pnpm run build
        Pop-Location
    }
    "eval-fixture" {
        Write-Host "==> Running Q01-Q20 and E01-E22 fixture regression against isolated test DB..."
        Push-Location "$Root\server"
        uv run pytest -v
        Pop-Location
    }
    "benchmark" {
        Write-Host "==> Running independent RAG benchmark on synthetic I1 dataset (isolated test DB)..."
        Push-Location "$Root\server"
        uv run python ..\evals\benchmark.py --dataset ..\evals\datasets\synthetic_i1.json --out-json ..\evals\benchmark_synthetic_latest.json --out-md ..\evals\benchmark_synthetic_latest.md
        Pop-Location
    }
    "test-e2e" {
        Write-Host "==> Running Playwright E2E suite (requires API, Worker, and Web running)..."
        Push-Location "$Root\web"
        pnpm run test:e2e
        Pop-Location
    }
}
