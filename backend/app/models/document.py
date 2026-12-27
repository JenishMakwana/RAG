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
        # A user cannot index the exact same file twice in the same chat.
        # COALESCE keeps direct uploads (session_id=NULL) in the same uniqueness scope.
        Index(
            "uq_documents_user_content_session",
            "user_id",
            "content_hash",
            sa.func.coalesce(session_id, ""),
            unique=True,
        ),
    )
