from __future__ import annotations

import argparse
import sys
from pathlib import Path

from app.core.config import Settings, get_settings
from app.core.winloop import run_async
from app.db.session import get_session_factory

# Allow importing tests.fixtures when run from server/
REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))


def assert_seeding_allowed(settings: Settings) -> None:
    """Strictly refuse seeding synthetic S1-S4 fixtures whenever DEMO_MODE is off or APP_ENV=production."""
    if not settings.demo_mode or settings.app_env.lower() == "production":
        raise RuntimeError(
            "Refusing to seed synthetic mock fixtures: requires DEMO_MODE=true and APP_ENV!=production."
        )


async def _run(mode: str, login: str, password: str) -> None:
    from tests.fixtures.mock_corpus import seed_mock_environment

    settings = get_settings()
    assert_seeding_allowed(settings)
    factory = get_session_factory()
    async with factory() as db:
        res = await seed_mock_environment(
            db, factory, mode=mode, admin_login=login, admin_password=password
        )
        print(f"Seed complete (mode={mode}): admin={res['admin_id']} docs={list(res['docs'].keys())}")


def main() -> None:
    parser = argparse.ArgumentParser(description="Seed Policy Tong isolated mock fixtures (S1-S4).")
    parser.add_argument(
        "--mode",
        choices=["unpublished_s1", "s2_only", "published_all"],
        default="published_all",
    )
    parser.add_argument("--admin-login", default="admin")
    parser.add_argument("--admin-password", default="Admin123456!")
    args = parser.parse_args()
    run_async(_run(args.mode, args.admin_login, args.admin_password))


if __name__ == "__main__":
    main()
