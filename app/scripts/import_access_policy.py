"""Import a versioned YAML access policy into Meta MySQL."""

import argparse
import asyncio
import json
from pathlib import Path

import yaml

from app.clients.mysql_client_manager import meta_mysql_client_manager
from app.security.policy_import import AccessPolicyDocument, AccessPolicyImporter


async def import_policy(path: Path) -> dict[str, int]:
    document = AccessPolicyDocument.model_validate(
        yaml.safe_load(path.read_text(encoding="utf-8"))
    )
    meta_mysql_client_manager.init()
    try:
        async with meta_mysql_client_manager.session_factory() as session:
            async with session.begin():
                return await AccessPolicyImporter(session).apply(document)
    finally:
        await meta_mysql_client_manager.close()


def main() -> None:
    parser = argparse.ArgumentParser(description="导入租户、主体、角色和数据授权")
    parser.add_argument("--file", required=True, type=Path)
    args = parser.parse_args()
    print(json.dumps(asyncio.run(import_policy(args.file)), ensure_ascii=False))


if __name__ == "__main__":
    main()
