"""CLI for the versioned metadata knowledge-base lifecycle."""

import argparse
import asyncio
import json
from pathlib import Path

from app.clients.embedding_client_manager import embedding_client_manager
from app.clients.es_client_manager import es_client_manager
from app.clients.mysql_client_manager import (
    dw_mysql_client_manager,
    meta_mysql_client_manager,
)
from app.clients.qdrant_client_manager import qdrant_client_manager
from app.repositories.es.value_es_repository import ValueESRepository
from app.repositories.mysql.dw.dw_mysql_repository import DWMySQLRepository
from app.repositories.mysql.meta.knowledge_build_repository import (
    KnowledgeBuildRepository,
)
from app.repositories.mysql.meta.meta_mysql_repository import MetaMySQLRepository
from app.repositories.qdrant.column_qdrant_repository import ColumnQdrantRepository
from app.repositories.qdrant.metric_qdrant_repository import MetricQdrantRepository
from app.services.meta_knowledge_service import MetaKnowledgeService


async def run_command(args: argparse.Namespace) -> dict:
    initialized = []
    try:
        for manager in (
            meta_mysql_client_manager,
            dw_mysql_client_manager,
            qdrant_client_manager,
            embedding_client_manager,
            es_client_manager,
        ):
            manager.init()
            initialized.append(manager)

        async with (
            meta_mysql_client_manager.session_factory() as meta_session,
            meta_mysql_client_manager.session_factory() as lock_session,
            dw_mysql_client_manager.session_factory() as dw_session,
        ):
            build_repository = KnowledgeBuildRepository(
                meta_session,
                lock_session=lock_session,
            )
            service = MetaKnowledgeService(
                meta_mysql_repository=MetaMySQLRepository(meta_session),
                dw_mysql_repository=DWMySQLRepository(dw_session),
                column_qdrant_repository=ColumnQdrantRepository(
                    qdrant_client_manager.client
                ),
                embedding_client=embedding_client_manager.get_client(),
                value_es_repository=ValueESRepository(es_client_manager.client),
                metric_qdrant_repository=MetricQdrantRepository(
                    qdrant_client_manager.client
                ),
                knowledge_build_repository=build_repository,
            )

            if args.command == "build":
                build_id = await service.build(
                    Path(args.conf),
                    build_id=args.build_id,
                )
                return {"command": "build", "build_id": build_id}
            if args.command == "validate":
                summary = await service.validate(args.build_id)
                return {
                    "command": "validate",
                    "build_id": args.build_id,
                    "summary": summary,
                }
            if args.command == "activate":
                await service.activate(args.build_id)
                return {"command": "activate", "build_id": args.build_id}
            if args.command == "rollback":
                build_id = await service.rollback()
                return {"command": "rollback", "build_id": build_id}
            if args.command == "cleanup":
                cleaned = await service.cleanup()
                return {"command": "cleanup", "cleaned_build_ids": cleaned}
            raise ValueError(f"未知命令：{args.command}")
    finally:
        for manager in reversed(initialized):
            await manager.close()


def create_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="元数据知识库版本生命周期")
    subparsers = parser.add_subparsers(dest="command", required=True)

    build_parser = subparsers.add_parser("build", help="构建隔离的新版本")
    build_parser.add_argument("-c", "--conf", required=True)
    build_parser.add_argument("--build-id")

    for command in ("validate", "activate"):
        command_parser = subparsers.add_parser(command)
        command_parser.add_argument("build_id")
    subparsers.add_parser("rollback")
    subparsers.add_parser("cleanup")
    return parser


def main() -> None:
    result = asyncio.run(run_command(create_parser().parse_args()))
    print(json.dumps(result, ensure_ascii=False, sort_keys=True))


if __name__ == "__main__":
    main()
