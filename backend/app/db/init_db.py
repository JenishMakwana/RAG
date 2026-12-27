from qdrant_client.http import models as rest
from langchain_qdrant import QdrantVectorStore
from qdrant_client import QdrantClient
from .session import engine
from .base_class import Base
from ..core.config import settings
# Import all models to ensure they are registered with Base
from ..models.user import User
from ..models.document import Document
from ..models.chat import ChatSession, ChatMessage
import sqlalchemy as sa
import datetime

def _remove_orphaned_qdrant_points(removed_docs, kept_scopes):
    """Delete Qdrant chunks belonging to removed duplicate Document rows.

    A metadata scope is (user_id, filename, session_id). If a kept document
    shares the exact same scope, its chunks cannot be distinguished from the
    duplicate's, so cleanup is skipped in that rare legacy case rather than
    deleting the kept document's vectors too.
    """
    if not removed_docs:
        return
    try:
        if not q_client.collection_exists(COLLECTION_NAME):
            return
    except Exception:
        return

    for doc in removed_docs:
        scope = (str(doc["user_id"]), doc["filename"], doc["session_id"])
        if scope in kept_scopes:
            continue
        must = [
            rest.FieldCondition(
                key="metadata.user_id",
                match=rest.MatchValue(value=str(doc["user_id"])),
            ),
            rest.FieldCondition(
                key="metadata.filename",
                match=rest.MatchValue(value=doc["filename"]),
            ),
        ]
        if doc["session_id"]:
            must.append(
                rest.FieldCondition(
                    key="metadata.session_id",
                    match=rest.MatchValue(value=doc["session_id"]),
                )
            )
        else:
            must.append(
                rest.IsEmptyCondition(is_empty=rest.PayloadField(key="metadata.session_id"))
            )
        try:
            q_client.delete(
                collection_name=COLLECTION_NAME,
                points_selector=rest.Filter(must=must),
            )
        except Exception:
            # Best-effort cleanup. DB uniqueness still prevents new duplicates.
            pass


def _deduplicate_documents(conn):
    """Remove existing per-user duplicate document rows, keeping the newest.

    Older databases may contain the same filename/hash uploaded into different
    chats. They are deduplicated before the unique indexes are created so the
    startup migration does not fail and leave duplicates behind.
    """
    rows = conn.execute(
        sa.text(
            "SELECT id, user_id, filename, session_id, content_hash "
            "FROM documents ORDER BY id DESC"
        )
    ).mappings().all()
    if not rows:
        return

    removed = []
    kept_scopes = set()

    # First pass: a user cannot have duplicate filenames.
    seen_filenames = set()
    survivors = []
    for row in rows:
        key = (str(row["user_id"]), row["filename"])
        if key in seen_filenames:
            removed.append(dict(row))
            continue
        seen_filenames.add(key)
        survivors.append(row)

    # Second pass: a user cannot have duplicate file content under another name.
    seen_hashes = set()
    for row in survivors:
        content_hash = row["content_hash"]
        key = (str(row["user_id"]), content_hash)
        if content_hash and key in seen_hashes:
            removed.append(dict(row))
            continue
        if content_hash:
            seen_hashes.add(key)
        kept_scopes.add((str(row["user_id"]), row["filename"], row["session_id"]))

    if not removed:
        return

    for row in removed:
        conn.execute(sa.text("DELETE FROM documents WHERE id = :id"), {"id": row["id"]})
    conn.commit()
    _remove_orphaned_qdrant_points(removed, kept_scopes)


def safe_migrate():
    """Add new columns to existing tables without destroying data."""
    with engine.connect() as conn:
        inspector = sa.inspect(engine)
        
        # Documents migration
        existing_doc_cols = [c['name'] for c in inspector.get_columns('documents')]
        if 'chunk_count' not in existing_doc_cols:
            conn.execute(sa.text("ALTER TABLE documents ADD COLUMN chunk_count INTEGER"))
        if 'embed_time_seconds' not in existing_doc_cols:
            conn.execute(sa.text("ALTER TABLE documents ADD COLUMN embed_time_seconds REAL"))
        if 'content_hash' not in existing_doc_cols:
            conn.execute(sa.text("ALTER TABLE documents ADD COLUMN content_hash VARCHAR(64)"))

        # Clean up duplicates created before uniqueness became account-wide.
        _deduplicate_documents(conn)

        # Replace the old per-session dedup index with per-user unique indexes.
        try:
            conn.execute(sa.text("DROP INDEX IF EXISTS uq_documents_user_content_session"))
        except Exception:
            pass
        for index_name, columns in (
            ("uq_documents_user_content_hash", "user_id, content_hash"),
            ("uq_documents_user_filename", "user_id, filename"),
        ):
            try:
                conn.execute(sa.text(
                    f"CREATE UNIQUE INDEX IF NOT EXISTS {index_name} "
                    f"ON documents ({columns})"
                ))
            except Exception as index_err:
                print(f"Document dedup index note ({index_name}): {index_err}")
            
        # Users migration
        existing_user_cols = [c['name'] for c in inspector.get_columns('users')]
        if 'is_active' not in existing_user_cols:
            # Use 1 for SQLite, TRUE for Postgres
            default_val = "TRUE" if settings.USE_POSTGRES else "1"
            conn.execute(sa.text(f"ALTER TABLE users ADD COLUMN is_active BOOLEAN DEFAULT {default_val}"))
        if 'email' not in existing_user_cols:
            conn.execute(sa.text("ALTER TABLE users ADD COLUMN email TEXT UNIQUE"))
            
        conn.commit()

def init_db():
    Base.metadata.create_all(bind=engine)
    try:
        safe_migrate()
    except Exception as e:
        print(f"Migration note: {e}")

def get_qdrant_client():
    if settings.QDRANT_URL:
        return QdrantClient(url=settings.QDRANT_URL, api_key=settings.QDRANT_API_KEY or None)
    if settings.QDRANT_PATH == ":memory:":
         return QdrantClient(":memory:")
    return QdrantClient(path=settings.QDRANT_PATH)

q_client = get_qdrant_client()

COLLECTION_NAME = settings.COLLECTION_NAME

def init_qdrant():
    global q_client
    if not q_client.collection_exists(COLLECTION_NAME):
        q_client.create_collection(
            collection_name=COLLECTION_NAME,
            vectors_config=rest.VectorParams(size=768, distance=rest.Distance.COSINE),
        )
    
    # Create payload indexes for efficient and required filtering in production
    for field in ["metadata.user_id", "metadata.session_id", "metadata.filename"]:
        try:
            q_client.create_payload_index(
                collection_name=COLLECTION_NAME,
                field_name=field,
                field_schema=rest.PayloadSchemaType.KEYWORD,
            )
            print(f"[+] Payload index verified for: {field}")
        except Exception as idx_err:
            print(f"[-] Index creation note for {field}: {idx_err}")

    # Metadata backfill can scan the entire collection and must not block
    # every cold start in production. Run it explicitly when maintenance is needed.
    if settings.BACKFILL_QDRANT_METADATA_ON_STARTUP:
        try:
            backfill_missing_metadata()
        except Exception as e:
            print(f"Backfill error: {e}")

def backfill_missing_metadata():
    """Detects documents with missing total_pages/timestamp and repairs them."""
    global q_client
    offset = None
    doc_stats = {} # filename -> max_page
    points_to_fix = []
    
    # 1. Scan for missing data
    while True:
        res, offset = q_client.scroll(
            collection_name=COLLECTION_NAME,
            limit=100,
            offset=offset,
            with_payload=True,
            with_vectors=False
        )
        for p in res:
            meta = p.payload.get("metadata", {})
            fname = meta.get("filename")
            page = meta.get("page")
            if fname:
                if fname not in doc_stats: doc_stats[fname] = 0
                if page and isinstance(page, int) and page > doc_stats[fname]:
                    doc_stats[fname] = page
                
                if "total_pages" not in meta or "ingestion_timestamp" not in meta:
                    points_to_fix.append(p)
        if offset is None: break

    if not points_to_fix:
        return

    print(f"Repairing metadata for {len(points_to_fix)} chunks...")
    now = datetime.datetime.now().isoformat()
    for p in points_to_fix:
        meta = p.payload.get("metadata", {}).copy()
        fname = meta.get("filename")
        if "total_pages" not in meta:
            meta["total_pages"] = doc_stats.get(fname, meta.get("page", 1))
        if "ingestion_timestamp" not in meta:
            meta["ingestion_timestamp"] = now
            
        q_client.set_payload(
            collection_name=COLLECTION_NAME,
            payload={"metadata": meta},
            points=[p.id]
        )

def get_vector_store(embeddings):
    return QdrantVectorStore(
        client=q_client,
        collection_name=COLLECTION_NAME,
        embedding=embeddings,
    )
