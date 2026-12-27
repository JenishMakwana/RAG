import uuid
import os
import time
import hashlib
from fastapi import APIRouter, Depends, HTTPException, status, File, UploadFile, Form
from sqlalchemy.orm import Session
from sqlalchemy.exc import IntegrityError
from langchain_core.documents import Document as LCDocument
from ... import deps
from ....core.config import settings
from ....core.utils import read_upload_limited
from ....db.init_db import q_client, COLLECTION_NAME, get_vector_store
from ....models.user import User
from ....models.document import Document
from ....services.pdf_processor import process_pdf
from ....services.rag_service import get_rag_service
from qdrant_client.http import models as rest

router = APIRouter()

@router.post("/upload")
async def upload_document(
    file: UploadFile = File(...), 
    session_id: str = Form(None),
    db: Session = Depends(deps.get_db),
    current_user: User = Depends(deps.get_current_active_user)
):
    original_filename = os.path.basename(file.filename or "").strip()
    if not original_filename or len(original_filename) > 255:
        raise HTTPException(status_code=400, detail="Invalid filename.")
    if not original_filename.lower().endswith(".pdf"):
        raise HTTPException(status_code=415, detail="Only PDF documents are supported.")

    if session_id:
        session_id = session_id.strip() or None
    if session_id:
        from ....models.chat import ChatSession

        existing_session = db.query(ChatSession).filter(ChatSession.id == session_id).first()
        if existing_session and existing_session.user_id != str(current_user.id):
            raise HTTPException(
                status_code=403,
                detail="You do not have access to this chat session.",
            )

    # A user must not have duplicate documents. Enforce filename uniqueness per
    # user (across chats/sessions) before doing expensive parsing/embedding work.
    filename_owner = db.query(Document).filter(
        Document.user_id == str(current_user.id),
        Document.filename == original_filename,
    ).first()
    if filename_owner:
        raise HTTPException(
            status_code=409,
            detail=(
                f"Document '{original_filename}' is already indexed for this account. "
                "Duplicate documents are not allowed."
            ),
        )

    try:
        file_header = await file.read(5)
        await file.seek(0)
    except Exception:
        raise HTTPException(status_code=400, detail="Unable to read uploaded file.")
    if file_header != b"%PDF-":
        raise HTTPException(status_code=415, detail="The uploaded file is not a valid PDF.")

    try:
        file_bytes = await read_upload_limited(file, settings.MAX_UPLOAD_SIZE_MB * 1024 * 1024)
    except ValueError as exc:
        raise HTTPException(status_code=413, detail=str(exc))

    # Hash the raw uploaded bytes before PDF parsing/model loading. This makes
    # duplicate detection cheap and avoids regenerating embeddings for the
    # exact same file even when the filename was changed.
    content_hash = hashlib.sha256(file_bytes).hexdigest()

    existing_document = db.query(Document).filter(
        Document.user_id == str(current_user.id),
        Document.content_hash == content_hash,
    ).first()
    if existing_document:
        raise HTTPException(
            status_code=409,
            detail=(
                f"This document is already indexed for this account as '{existing_document.filename}'. "
                "Duplicate documents are not allowed, so no new embeddings were generated."
            ),
        )

    temp_path = os.path.join(settings.BASE_DIR, f"temp_{uuid.uuid4().hex}.pdf")
    with open(temp_path, "wb") as buffer:
        buffer.write(file_bytes)

    start_time = time.time()
    point_ids = []
    cleanup_vectors = False
    try:
        chunks = process_pdf(temp_path, current_user.id, original_filename, session_id)
        if not chunks:
            raise HTTPException(status_code=400, detail="No text extracted")
        
        # Load the heavy RAG models only when document processing actually needs them.
        rag_service = get_rag_service()

        # Legal Audit
        text_sample = "\n".join([c["text"] for c in chunks[:3]])
        if not rag_service.validate_is_legal(text_sample):
            raise HTTPException(status_code=400, detail="Not a legal document")
        
        # Deterministic point IDs make retries idempotent and allow cleanup even
        # if vector insertion fails partway through a batch.
        point_ids = [
            str(uuid.uuid5(uuid.NAMESPACE_URL, f"document:{current_user.id}:{content_hash}:{index}"))
            for index in range(len(chunks))
        ]
        vector_store = get_vector_store(rag_service.embeddings)
        docs = [LCDocument(page_content=c["text"], metadata=c["metadata"]) for c in chunks]
        cleanup_vectors = True
        vector_store.add_documents(docs, ids=point_ids)
        
        embed_time = time.time() - start_time
        new_doc = Document(
            user_id=str(current_user.id), 
            filename=original_filename,
            session_id=session_id,
            content_hash=content_hash,
            chunk_count=len(chunks),
            embed_time_seconds=round(embed_time, 2)
        )
        db.add(new_doc)
        try:
            db.commit()
        except IntegrityError:
            db.rollback()
            # Race-condition safety: another request indexed the same user document first.
            raise HTTPException(
                status_code=409,
                detail="This document is already indexed for this account. Duplicate documents are not allowed.",
            )
        cleanup_vectors = False
        return {
            "message": f"Successfully indexed {original_filename}",
            "chunks": len(chunks),
            "time": round(embed_time, 2)
        }
    except Exception:
        # If indexing fails after vectors were added (validation/DB/other error),
        # remove all planned point IDs so chunks are not left behind without a
        # persisted document record.
        if cleanup_vectors and point_ids:
            try:
                q_client.delete(
                    collection_name=COLLECTION_NAME,
                    points_selector=rest.PointIdsList(points=point_ids),
                )
            except Exception:
                # Best-effort cleanup; DB remains the source of truth for ownership.
                pass
        raise
    finally:
        if os.path.exists(temp_path):
            os.remove(temp_path)

@router.get("/")
def get_user_documents(db: Session = Depends(deps.get_db), current_user: User = Depends(deps.get_current_active_user)):
    from ....models.chat import ChatSession
    
    # Efficiently join Document and ChatSession to avoid N+1 queries (lookup speed-up)
    query_results = db.query(Document, ChatSession.title).outerjoin(
        ChatSession, Document.session_id == ChatSession.id
    ).filter(Document.user_id == str(current_user.id)).all()
    
    results = []
    for doc, chat_title in query_results:
        results.append({
            "id": doc.id,
            "filename": doc.filename,
            "date": doc.upload_date,
            "session_id": doc.session_id,
            "session_title": chat_title or "Direct Upload",
            "chunks": doc.chunk_count or 0,
            "embed_time": doc.embed_time_seconds or 0
        })
    return {"documents": results}

@router.get("/session/{session_id}")
def get_session_documents(
    session_id: str, 
    db: Session = Depends(deps.get_db), 
    current_user: User = Depends(deps.get_current_active_user)
):
    docs = db.query(Document).filter(
        Document.user_id == str(current_user.id),
        Document.session_id == session_id
    ).all()
    return {
        "documents": [{"filename": d.filename, "chunks": d.chunk_count} for d in docs]
    }

@router.delete("/{filename}")
def delete_document(filename: str, db: Session = Depends(deps.get_db), current_user: User = Depends(deps.get_current_active_user)):
    # Find all variants (different sessions) of this filename for this user
    docs = db.query(Document).filter(Document.user_id == str(current_user.id), Document.filename == filename).all()
    if not docs:
        raise HTTPException(status_code=404, detail="Document not found")
        
    for doc in docs:
        db.delete(doc)
    db.commit()
    
    q_client.delete(
        collection_name=COLLECTION_NAME,
        points_selector=rest.Filter(
            must=[
                rest.FieldCondition(key="metadata.user_id", match=rest.MatchValue(value=str(current_user.id))),
                rest.FieldCondition(key="metadata.filename", match=rest.MatchValue(value=filename))
            ]
        )
    )
    return {"message": f"Deleted all instances of {filename}"}
