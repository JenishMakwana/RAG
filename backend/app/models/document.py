from sqlalchemy import Column, Integer, String, DateTime, Float, Index
from datetime import datetime
from ..db.base_class import Base
import sqlalchemy as sa

class Document(Base):
    __tablename__ = "documents"
    id = Column(Integer, primary_key=True, index=True)
    user_id = Column(String, index=True)
    session_id = Column(String, index=True, nullable=True)
    filename = Column(String)
    upload_date = Column(DateTime, default=datetime.utcnow)
    chunk_count = Column(Integer, nullable=True)
    embed_time_seconds = Column(Float, nullable=True)
    content_hash = Column(String(64), nullable=True, index=True)

    __table_args__ = (
        # A user must not have duplicate documents. Uniqueness is account-wide
        # (not per chat/session) so the same file cannot be re-indexed across
        # different chats.
        Index(
            "uq_documents_user_content_hash",
            "user_id",
            "content_hash",
            unique=True,
        ),
        Index(
            "uq_documents_user_filename",
            "user_id",
            "filename",
            unique=True,
        ),
    )
