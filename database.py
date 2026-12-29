import os
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import create_async_engine, async_sessionmaker

try:
    from dotenv import load_dotenv
    load_dotenv()
except ImportError:
    pass

from models import Base, Service

# Беремо URL з .env, або використовуємо дефолтний для Docker
DB_URL = os.getenv("DATABASE_URL", "postgresql+asyncpg://postgres:postgres@db:5432/barbershop")

engine = create_async_engine(DB_URL, echo=False)
async_session_maker = async_sessionmaker(engine, expire_on_commit=False)

BLOCK_SERVICE_ID = 999

DEFAULT_SERVICES = (
    ("Чоловіча стрижка", 450, 60),
    ("Стрижка бороди", 300, 30),
    ("Комплекс (стрижка + борода)", 700, 90),
    ("Дитяча стрижка", 350, 45),
)


async def init_db():
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
        if conn.dialect.name == "postgresql":
            await conn.execute(text("ALTER TABLE invite_tokens ADD COLUMN IF NOT EXISTS target_tg_id BIGINT"))
            await conn.execute(text("ALTER TABLE invite_tokens ADD COLUMN IF NOT EXISTS expires_at TIMESTAMPTZ"))

    async with async_session_maker() as session:
        block_service = await session.get(Service, BLOCK_SERVICE_ID)
        if not block_service:
            session.add(Service(id=BLOCK_SERVICE_ID, name="Блокування часу", price=0, duration=60))
            await session.commit()

        existing_public = await session.execute(
            select(Service.id).where(Service.id != BLOCK_SERVICE_ID).limit(1)
        )
        if existing_public.scalar_one_or_none() is None:
            for name, price, duration in DEFAULT_SERVICES:
                session.add(Service(name=name, price=price, duration=duration))
            await session.commit()
