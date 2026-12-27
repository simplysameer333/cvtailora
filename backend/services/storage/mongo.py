"""MongoDB storage backend.

For hosts whose disk is wiped on every deploy (Railway without a volume). Files are
capped at 5 MB on upload, so each fits in one document (MongoDB's limit is 16 MB).
"""
from __future__ import annotations

from datetime import datetime

from database import get_db

from .base import BaseStorage


class MongoStorageBackend(BaseStorage):

    async def save(self, key: str, data: bytes, content_type: str = "application/octet-stream") -> str:
        await get_db().stored_files.replace_one(
            {"_id": key},
            {"data": data, "content_type": content_type, "created_at": datetime.utcnow()},
            upsert=True,
        )
        return key

    async def load(self, key: str) -> bytes:
        doc = await get_db().stored_files.find_one({"_id": key})
        if not doc:
            raise FileNotFoundError(f"Storage key not found: {key!r}")
        return bytes(doc["data"])

    async def delete(self, key: str) -> None:
        await get_db().stored_files.delete_one({"_id": key})

    async def exists(self, key: str) -> bool:
        return await get_db().stored_files.count_documents({"_id": key}, limit=1) > 0
