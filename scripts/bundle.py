"""Архив fm-data.tar.gz для показа на другом ноутбуке: make bundle.

В архиве data/fm.sqlite, головы laya без логов и веса модели laya из кэша Hugging Face:
только Qwen3.5-0.8B и vega-U той ревизии, что записана в refs/main.
"""

import os
import sys
import tarfile
from pathlib import Path

HEADS = ("manifest.json", "heads.npz", "calibration.json")
MODELS = ("models--Qwen--Qwen3.5-0.8B", "models--nandakishorm--vega-U")


def hf_cache() -> Path:
    home = Path(os.environ.get("HF_HOME", Path.home() / ".cache/huggingface"))
    return Path(os.environ.get("HF_HUB_CACHE", home / "hub"))


def model_files(cache: Path, repo: str):
    """refs/main и файлы снимка этой ревизии; ссылки на blobs раскрываются в файлы."""
    ref = cache / repo / "refs" / "main"
    yield ref
    yield from sorted((cache / repo / "snapshots" / ref.read_text().strip()).rglob("*"))


def main(out: str) -> None:
    cache = hf_cache()
    with tarfile.open(out, "w:gz", dereference=True) as tar:
        tar.add("data/fm.sqlite")
        for name in HEADS:
            tar.add(f"data/judge/{name}")
        for repo in MODELS:
            for path in model_files(cache, repo):
                if path.is_file():
                    tar.add(path, arcname=f"data/models/{path.relative_to(cache)}")
    print(f"{out}: {Path(out).stat().st_size / 2**20:.0f} МБ")


if __name__ == "__main__":
    main(sys.argv[1])
