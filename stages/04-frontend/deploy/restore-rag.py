"""Validate a restored RAG backup against isolated PostgreSQL and Qdrant.

This helper runs inside the pinned RAG image with PYTHONPATH=/app and offline
model settings. It never reads production credentials or activates a release.
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import pathlib
import re
import sys
import tarfile
import uuid

import asyncpg
import httpx

sys.dont_write_bytecode = True


async def verify(args):
    root = args.backup
    alias = getattr(args, "collection", "powersystem_rag_active")
    if not re.fullmatch(r"powersystem_rag_[A-Za-z0-9_-]{1,140}", alias):
        raise ValueError("registered_restore_collection_required")
    checks = {}

    conn = await asyncpg.connect(args.database_url_file.read_text(encoding="utf-8").strip())
    try:
        checks["history_rows_restored"] = await conn.fetchval("SELECT COUNT(*) FROM rag_turns") > 0
        checks["sessions_restored"] = await conn.fetchval("SELECT COUNT(*) FROM rag_sessions") > 0
        if args.history_file:
            before = json.loads(args.history_file.read_text(encoding="utf-8"))
            rows = await conn.fetch(
                "SELECT question,response FROM rag_turns WHERE session_id=$1 ORDER BY id",
                uuid.UUID(before["session_id"]))
            expected = before["history"]["turns"]
            checks["saved_history_content_restored"] = (
                len(rows) == len(expected) and
                all(row["question"] == turn["question"] and
                    json.loads(row["response"]) == turn["response"]
                    for row, turn in zip(rows, expected)))
    finally:
        await conn.close()

    with tarfile.open(root / "rag-vectors.tar") as archive, \
            httpx.Client(base_url=args.qdrant_url, timeout=120, trust_env=False) as client:
        metadata = json.load(archive.extractfile("metadata.json"))
        for row in metadata["collections"]:
            with archive.extractfile(row["snapshot"]) as stream:
                digest = hashlib.sha256()
                while block := stream.read(1024 * 1024):
                    digest.update(block)
                stream.seek(0)
                response = client.post(
                    "/collections/" + row["name"] + "/snapshots/upload",
                    params={"priority": "snapshot", "checksum": digest.hexdigest()},
                    files={"snapshot": (row["snapshot"], stream, "application/octet-stream")})
                response.raise_for_status()
        aliases = [item for item in metadata["aliases"]
                   if item["collection_name"] in {row["name"] for row in metadata["collections"]}]
        response = client.post("/collections/aliases",
                               json={"actions": [{"create_alias": item} for item in aliases]})
        response.raise_for_status()
        active = next(item["collection_name"] for item in aliases
                      if item["alias_name"] == alias)
        count = client.get("/collections/" + active).json()["result"]["points_count"]
        checks["vectors_restored"] = count > 0

        from rag_agent.knowledge import Embedding  # imported only inside the fixed RAG image

        embedding = Embedding(str(root / "rag-model"))
        vector = embedding.encode(["平台容器部署"], True)[0]
        response = client.post("/collections/" + alias + "/points/query",
                               json={"query": vector, "limit": 5, "with_payload": True})
        response.raise_for_status()
        checks["model_and_semantic_query_restored"] = (
            len(response.json()["result"]["points"]) == 5)

    result = {"passed": all(checks.values()), "checks": checks, "points": count}
    args.report.write_text(json.dumps(result, indent=2), encoding="utf-8")
    print(json.dumps(result))
    return result["passed"]


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--backup", type=pathlib.Path, required=True)
    parser.add_argument("--database-url-file", type=pathlib.Path, required=True)
    parser.add_argument("--qdrant-url", required=True)
    parser.add_argument("--report", type=pathlib.Path, required=True)
    parser.add_argument("--history-file", type=pathlib.Path)
    parser.add_argument("--collection", default="powersystem_rag_active")
    args = parser.parse_args(argv)
    return 0 if asyncio.run(verify(args)) else 1


if __name__ == "__main__":
    raise SystemExit(main())
