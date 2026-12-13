from fastapi import FastAPI
from sqlalchemy import text

from app.database import engine
from app.routers import auctions, auth, chits, collections, passbook, users

app = FastAPI(title="Chitti Pata API", version="0.1.0")
app.include_router(auth.router)
app.include_router(users.router)
app.include_router(chits.router)
app.include_router(auctions.router)
app.include_router(collections.router)
app.include_router(passbook.router)


@app.get("/health", tags=["health"])
async def health() -> dict:
    async with engine.connect() as conn:
        await conn.execute(text("SELECT 1"))
    return {"status": "ok", "db": "ok"}
