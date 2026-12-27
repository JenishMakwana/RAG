"""Helpers for document metadata operations that are safe to reuse from API and chat flows."""

from sqlalchemy.orm import Session

from ..models.document import Document


def list_user_documents(
    db: Session,
    user_id: str,
    session_id: str | None = None,
) -> list[dict]:
    """Return document metadata owned by the authenticated user.

    The caller must provide the user id derived from the authenticated session.
    An optional session id narrows the result to documents in that chat.
    """
    query = db.query(Document).filter(Document.user_id == str(user_id))

    if session_id is not None:
        query = query.filter(Document.session_id == session_id)

    documents = query.order_by(Document.upload_date.desc()).all()

    return [
        {
            "id": doc.id,
            "filename": doc.filename,
            "date": doc.upload_date,
            "session_id": doc.session_id,
            "chunks": doc.chunk_count or 0,
            "embed_time": doc.embed_time_seconds or 0,
        }
        for doc in documents
    ]
