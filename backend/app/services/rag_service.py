import os
import logging
import threading
import torch
from langchain_huggingface import HuggingFaceEmbeddings
from langchain_google_genai import ChatGoogleGenerativeAI
from langchain_groq import ChatGroq
from langchain_core.messages import HumanMessage, SystemMessage
from sentence_transformers import CrossEncoder
from ..core.config import settings
import langsmith as ls
from langsmith import traceable

# Suppress noisy logs
logging.getLogger("sentence_transformers").setLevel(logging.ERROR)
logging.getLogger("transformers").setLevel(logging.ERROR)

class ResilientLLMProxy:
    """
    A transparent proxy wrapper for LangChain chat models that provides 
    resilient runtime failover. If the primary LLM fails (e.g. rate limit, 
    service down), it automatically switches to the backup LLM.
    """
    def __init__(self, primary, backup=None):
        self.primary = primary
        self.backup = backup

    def invoke(self, *args, **kwargs):
        try:
            return self.primary.invoke(*args, **kwargs)
        except Exception as e:
            if self.backup:
                print(f"\n⚠️ [RUNTIME FAILOVER] Primary LLM ({type(self.primary).__name__}) failed: {e}.\n"
                      f"🔄 Falling back to Backup LLM ({type(self.backup).__name__})...")
                return self.backup.invoke(*args, **kwargs)
            raise e

    async def ainvoke(self, *args, **kwargs):
        try:
            return await self.primary.ainvoke(*args, **kwargs)
        except Exception as e:
            if self.backup:
                print(f"\n⚠️ [RUNTIME FAILOVER] Primary LLM ({type(self.primary).__name__}) failed: {e}.\n"
                      f"🔄 Falling back to Backup LLM ({type(self.backup).__name__})...")
                return await self.backup.ainvoke(*args, **kwargs)
            raise e

    async def astream(self, *args, **kwargs):
        try:
            async for chunk in self.primary.astream(*args, **kwargs):
                yield chunk
        except Exception as e:
            if self.backup:
                print(f"\n⚠️ [RUNTIME FAILOVER] Primary LLM ({type(self.primary).__name__}) streaming failed: {e}.\n"
                      f"🔄 Falling back to Backup LLM ({type(self.backup).__name__})...")
                async for chunk in self.backup.astream(*args, **kwargs):
                    yield chunk
            else:
                raise e

    def stream(self, *args, **kwargs):
        try:
            for chunk in self.primary.stream(*args, **kwargs):
                yield chunk
        except Exception as e:
            if self.backup:
                print(f"\n⚠️ [RUNTIME FAILOVER] Primary LLM ({type(self.primary).__name__}) streaming failed: {e}.\n"
                      f"🔄 Falling back to Backup LLM ({type(self.backup).__name__})...")
                for chunk in self.backup.stream(*args, **kwargs):
                    yield chunk
            else:
                raise e

class RAGService:
    def __init__(self):
        device = "cuda" if torch.cuda.is_available() else "cpu"
        print(f"Loading {settings.EMBEDDING_MODEL_NAME} on {device}...")
        self.embeddings = HuggingFaceEmbeddings(
            model_name=settings.EMBEDDING_MODEL_NAME,
            model_kwargs={"device": device}
        )
        
        print(f"Loading {settings.RERANKER_MODEL_NAME} on {device}...")
        dtype = torch.float16 if device == "cuda" else torch.float32
        self.reranker = CrossEncoder(
            settings.RERANKER_MODEL_NAME, 
            trust_remote_code=True,
            device=device,
            automodel_args={"torch_dtype": dtype}
        )
        
        # Initialize Resilient LLMs
        self.llm = self._setup_llms()

    def _setup_llms(self):
        # Diagnostics
        groq_key_len = len(settings.GROQ_API_KEY) if settings.GROQ_API_KEY else 0
        gemini_key_len = len(settings.GEMINI_API_KEY) if settings.GEMINI_API_KEY else 0
        print(f"[DIAGNOSTICS] ACTIVE_LLM: {settings.ACTIVE_LLM}")
        print(f"[DIAGNOSTICS] GROQ_API_KEY length: {groq_key_len}, model: {settings.GROQ_MODEL_NAME}")
        print(f"[DIAGNOSTICS] GEMINI_API_KEY length: {gemini_key_len}, model: {settings.LLM_MODEL_NAME}")

        # 1. Initialize Groq model if key is present
        groq_model = None
        if settings.GROQ_API_KEY:
            try:
                groq_model = ChatGroq(
                    model_name=settings.GROQ_MODEL_NAME,
                    temperature=settings.LLM_TEMPERATURE,
                    groq_api_key=settings.GROQ_API_KEY,
                    max_retries=settings.LLM_MAX_RETRIES
                )
                print("[+] Groq model initialized successfully.")
            except Exception as e:
                import traceback
                print(f"[-] Failed to initialize Groq model: {e}")
                traceback.print_exc()

        # 2. Initialize Gemini model if key is present
        gemini_model = None
        if settings.GEMINI_API_KEY:
            try:
                gemini_model = ChatGoogleGenerativeAI(
                    model=settings.LLM_MODEL_NAME, 
                    google_api_key=settings.GEMINI_API_KEY,
                    temperature=settings.LLM_TEMPERATURE,
                    max_retries=settings.LLM_MAX_RETRIES
                )
                print("[+] Gemini model initialized successfully.")
            except Exception as e:
                import traceback
                print(f"[-] Failed to initialize Gemini model: {e}")
                traceback.print_exc()

        # 3. Configure primary and backup models based on active preference
        primary = None
        backup = None

        if settings.ACTIVE_LLM == "groq" and groq_model:
            primary = groq_model
            backup = gemini_model
        elif gemini_model:
            primary = gemini_model
            backup = groq_model
        else:
            primary = groq_model or gemini_model
            backup = None

        if not primary:
            raise ValueError(
                f"CRITICAL: No LLM models could be initialized! Please configure at least "
                f"one valid API key (GEMINI_API_KEY or GROQ_API_KEY) in your environment. "
                f"Diagnostics: Groq Key Length={groq_key_len}, Gemini Key Length={gemini_key_len}"
            )

        print(f"[+] Resilient LLM System loaded successfully.")
        print(f"    - Primary Provider: {type(primary).__name__} (Model: {getattr(primary, 'model_name', getattr(primary, 'model', 'default'))})")
        print(f"    - Backup Provider: {type(backup).__name__ if backup else 'None'}")
        
        return ResilientLLMProxy(primary=primary, backup=backup)

    @traceable
    def rerank_results(self, query, candidates):
        if not candidates:
            return []
        try:
            cross_inp = [[query, c] for c in candidates]
            scores = self.reranker.predict(cross_inp, batch_size=16, show_progress_bar=False, convert_to_tensor=True)
            return scores.tolist()
        except Exception as e:
            print(f"Reranker Error: {e}. Falling back to default order.")
            return [1.0 - (i * 0.01) for i in range(len(candidates))]

    def detect_intent(self, query: str) -> str:
        query = query.lower().strip()

        # Document-list requests are metadata queries, not semantic document
        # retrieval queries. They must be handled deterministically so the
        # answer does not depend on embedding similarity or the LLM.
        document_list_phrases = [
            "list my documents",
            "list the documents",
            "show my documents",
            "show the documents",
            "what documents",
            "which documents",
            "what files",
            "which files",
            "uploaded documents",
            "uploaded files",
            "documents uploaded",
            "files uploaded",
            "documents available",
            "available documents",
            "my documents",
            "my files",
        ]
        if "document" in query or "file" in query:
            if any(phrase in query for phrase in document_list_phrases):
                return "DOCUMENT_LIST"

        if any(word in query for word in ["summary", "summarize", "brief", "overview"]):
            return "SUMMARY"
        elif any(word in query for word in ["judgment", "outcome", "verdict", "decision"]):
            return "JUDGMENT"
        elif any(word in query for word in ["fact", "evidence", "background"]):
            return "FACTS"
        elif any(word in query for word in ["why", "reasoning", "analysis"]):
            return "REASONING"
        else:
            return "GENERAL"

    def get_dynamic_prompt(self, intent: str):
        base_rules = """
        CRITICAL RULES:
        1. Base your answer strictly on context.
        2. MISSING INFO: Answer naturally based ONLY on context, don't use repetitive disclaimers.
        3. LEGAL ONLY: If context isn't legal, refuse.
        4. STYLE: Plain text only. No markdown, no bold, no lists. Follow the requested intent in your tone.
        """
        prompts = {
            "SUMMARY": f"You are a Legal Clerk. Summarize the case background, issue, and outcome. {base_rules}",
            "JUDGMENT": f"You are a Judge. State the final legal outcome clearly. {base_rules}",
            "FACTS": f"You are a Legal Researcher. Extract facts and evidence. {base_rules}",
            "REASONING": f"You are a Constitutional Expert. Explain the reasoning behind the decision. {base_rules}",
            "GENERAL": f"You are a Legal Assistant. Answer the question based on context. {base_rules}"
        }
        return prompts.get(intent, prompts["GENERAL"])

    @traceable
    async def generate_answer_stream(self, query, context_list, brief=False, trace_metadata=None):
        intent = self.detect_intent(query)
        context_str = "\n\n".join(context_list)
        system_prompt = self.get_dynamic_prompt(intent)
        
        if brief:
            system_prompt += "\nINSTRUCTION: Be extremely concise. Focus strictly on the provided context."

        user_prompt = f"CONTEXT:\n{context_str}\n\nUSER QUESTION: {query}\n\nANSWER BASED ON INTENT ({intent}):"
        
        messages = [
            SystemMessage(content=system_prompt),
            HumanMessage(content=user_prompt)
        ]
        
        async for chunk in self.llm.astream(messages, config={"metadata": trace_metadata}):
            yield chunk.content

    def validate_is_legal(self, text_sample: str) -> bool:
        if not text_sample or len(text_sample.strip()) < 50:
            return True # Conservative default
        
        prompt = (
            "You are a legal document auditor. Is the following text sample from a legal or quasi-legal document? "
            "Count official court judgments, statutes, case summaries, legal commentaries, contracts, and academic legal articles as YES. "
            "Reject unrelated technical manuals, personal letters, or general news that doesn't reference specific law. "
            "Respond with 'YES' or 'NO' only.\n\n"
            f"TEXT SAMPLE:\n{text_sample[:1200]}"
        )
        try:
            response = self.llm.invoke(prompt)
            return "YES" in response.content.upper()
        except:
            return True


# Lazy singleton: keep heavy embedding/reranker model loading out of application startup.
# This allows lightweight endpoints such as GET / to respond immediately after a
# Hugging Face Space wakes from idle sleep.
_rag_service = None
_rag_service_lock = threading.Lock()


def get_rag_service():
    global _rag_service

    if _rag_service is None:
        with _rag_service_lock:
            if _rag_service is None:
                _rag_service = RAGService()

    return _rag_service
