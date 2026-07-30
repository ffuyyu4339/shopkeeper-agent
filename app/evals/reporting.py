"""为评测报告附加可复现且不含密钥的构建元数据。"""

from __future__ import annotations

import hashlib
import os
from pathlib import Path

import yaml

PROJECT_ROOT = Path(__file__).parents[2]


def _file_digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()[:16]


def _directory_digest(path: Path) -> str:
    digest = hashlib.sha256()
    for item in sorted(path.rglob("*")):
        if item.is_file():
            digest.update(item.relative_to(path).as_posix().encode())
            digest.update(item.read_bytes())
    return digest.hexdigest()[:16]


def build_report_metadata(*, suite_path: str | Path) -> dict[str, object]:
    models_path = PROJECT_ROOT / "config" / "models.yaml"
    models = yaml.safe_load(models_path.read_text(encoding="utf-8"))
    profile_name = models["default_profile"]
    deployment_name = models["profiles"][profile_name]["deployment"]
    deployment = models["deployments"][deployment_name]
    return {
        "code_sha": os.getenv("GITHUB_SHA") or os.getenv("CODE_SHA") or "local",
        "prompt_sha": _directory_digest(PROJECT_ROOT / "resources" / "prompts"),
        "knowledge_sha": os.getenv("KNOWLEDGE_BUILD_SHA") or "not-supplied",
        "suite_sha": _file_digest(Path(suite_path)),
        "model": {
            "profile": profile_name,
            "deployment": deployment_name,
            "provider": deployment["provider"],
            "name": deployment["model"],
        },
    }
