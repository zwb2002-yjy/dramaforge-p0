"""Prepare the application database before opening the API listener."""

import asyncio

from alembic import command
from alembic.config import Config

from app.providers.catalog_sync import sync_model_catalog
from app.shared.db import get_session_factory
from app.shared.model_registry import load_all_models


async def sync_catalog() -> None:
    load_all_models()
    async with get_session_factory()() as session, session.begin():
        await sync_model_catalog(session, apply=True)


if __name__ == "__main__":
    command.upgrade(Config("alembic.ini"), "head")
    asyncio.run(sync_catalog())
