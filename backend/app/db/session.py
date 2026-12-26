import os
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from ..core.config import settings

SQLALCHEMY_DATABASE_URL = settings.DATABASE_URL

# Ensure data directory exists for SQLite
if not settings.USE_POSTGRES:
    os_path = os.path.dirname(settings.SQLITE_DB_PATH)
    if os_path and not os.path.exists(os_path):
        os.makedirs(os_path, exist_ok=True)

connect_args = {"check_same_thread": False} if not settings.USE_POSTGRES else {}

engine_kwargs = {"connect_args": connect_args, "pool_pre_ping": True, "pool_recycle": 1800}
if settings.USE_POSTGRES or SQLALCHEMY_DATABASE_URL.startswith(("postgresql://", "postgresql+")):
    engine_kwargs.update({"pool_size": 5, "max_overflow": 5})

engine = create_engine(SQLALCHEMY_DATABASE_URL, **engine_kwargs)
SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)

def get_db():
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()
