from __future__ import annotations

import argparse

from app.auth.service import create_or_update_admin
from app.core.winloop import run_async
from app.db.session import get_session_factory


async def _run(login: str, password: str) -> None:
    factory = get_session_factory()
    async with factory() as db:
        user = await create_or_update_admin(db, login=login, password=password)
        print(f"Admin user ready: login={user.login} id={user.id}")


def main() -> None:
    parser = argparse.ArgumentParser(description="Create or update a Policy Tong admin user.")
    parser.add_argument("--login", required=True)
    parser.add_argument("--password", required=True)
    args = parser.parse_args()
    run_async(_run(args.login, args.password))


if __name__ == "__main__":
    main()
