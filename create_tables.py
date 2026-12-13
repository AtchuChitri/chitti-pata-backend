import asyncio
from sqlalchemy import inspect
from app.database import engine
from app.models import Base


async def main():
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
        names = await conn.run_sync(lambda c: inspect(c).get_table_names())
    print("tables:", sorted(names))
    await engine.dispose()

asyncio.run(main())
