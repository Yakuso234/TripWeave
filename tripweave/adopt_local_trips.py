"""Attach trips from a pre-account database to one account, from the local CLI."""

import argparse
from getpass import getpass

from .settings import Settings
from .storage import Store, StoreError


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("username")
    args = parser.parse_args()
    settings = Settings()
    database = (
        settings.database_url.get_secret_value() if settings.database_url else settings.database
    )
    store = Store(database)
    try:
        store.initialize()
        account = store.authenticate(args.username.lower(), getpass("账号密码: "))
        count = store.adopt_local_trips(account["id"])
    except StoreError as error:
        parser.exit(1, f"{error.detail}\n")
    finally:
        store.dispose()
    print(f"已归属 {count} 个本地行程。")


if __name__ == "__main__":
    main()
