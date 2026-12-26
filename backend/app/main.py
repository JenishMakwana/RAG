from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi import Request
from fastapi.responses import JSONResponse
from .core.rate_limit import rate_limiter, RATE_LIMIT_RULES, GLOBAL_RATE_LIMIT
import hashlib
from .api.api_v1.api import api_router
from .core.config import settings
from .db.init_db import init_db, init_qdrant
import uvicorn
import threading
from .services.model_manager import speech_model_manager

app = FastAPI(title=settings.PROJECT_NAME, version="1.0.0")


@app.middleware("http")
async def security_and_rate_limit_middleware(request: Request, call_next):
    # CORS is configured separately below; this middleware only handles quotas.
    if request.method == "OPTIONS":
        return await call_next(request)

    client = request.client.host if request.client else "unknown"
    authorization = request.headers.get("authorization", "")
    if authorization.lower().startswith("bearer "):
        # Use a one-way token fingerprint for authenticated quotas. Never store the token.
        client_key = "token:" + hashlib.sha256(authorization[7:].encode("utf-8")).hexdigest()[:32]
    else:
        client_key = "ip:" + client[:128]
    path = request.url.path.rstrip("/") or "/"

    # Reject obviously oversized requests before multipart/body parsing.
    content_length = request.headers.get("content-length")
    if content_length and content_length.isdigit():
        max_mb = settings.MAX_UPLOAD_SIZE_MB if path == "/documents/upload" else settings.MAX_VOICE_SIZE_MB if path == "/voice/transcribe" else 2
        if int(content_length) > max_mb * 1024 * 1024:
            return JSONResponse(status_code=413, content={"detail": f"Request exceeds the {max_mb} MB limit."})

    allowed, retry_after = rate_limiter.check(f"global:{client_key}", GLOBAL_RATE_LIMIT)
    if not allowed:
        return JSONResponse(status_code=429, content={"detail": "Too many requests. Please try again later."}, headers={"Retry-After": str(retry_after)})

    rule = RATE_LIMIT_RULES.get(path)
    if rule:
        allowed, retry_after = rate_limiter.check(f"{path}:{client_key}", rule)
        if not allowed:
            return JSONResponse(status_code=429, content={"detail": "Rate limit exceeded for this endpoint. Please try again later."}, headers={"Retry-After": str(retry_after)})

    response = await call_next(request)
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["X-Frame-Options"] = "DENY"
    response.headers["Referrer-Policy"] = "strict-origin-when-cross-origin"
    response.headers["Cache-Control"] = "no-store" if path.startswith(("/token", "/register", "/chat", "/documents", "/voice")) else "no-cache"
    return response

app.add_middleware(
    CORSMiddleware,
    allow_origins=[o.strip() for o in settings.CORS_ORIGINS.split(",") if o.strip()],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

@app.on_event("startup")
async def startup_event():
    init_db()
    init_qdrant()
    # Do not block API startup on large voice-model downloads/initialization.
    speech_model_manager.start_background_warmup()

app.include_router(api_router)

@app.api_route("/healthz", methods=["GET", "HEAD"])
def healthz():
    """Lightweight liveness endpoint for monitors and load balancers."""
    return {"status": "ok"}

@app.api_route("/", methods=["GET", "HEAD"])
def read_root():
    return {"status": "ok", "message": "Legal Case Law RAG Assistant API is running"}

if __name__ == "__main__":
    uvicorn.run("app.main:app", host="0.0.0.0", port=8001, reload=True)