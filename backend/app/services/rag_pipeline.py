import re
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
import chromadb
from langchain_chroma import Chroma
from langchain_core.documents import Document
from langchain_google_genai import GoogleGenerativeAIEmbeddings
from langchain_text_splitters import RecursiveCharacterTextSplitter

from app.core.config import Settings
from app.core.logging import logger
from app.services.llm_service import GeminiLLMService
from app.services.pdf_processor import ExtractedPage, extract_pdf_pages


RAG_SYSTEM_PROMPT = """You are ResearchMate AI, a rigorous academic research assistant.
Answer the user's question ONLY using the provided retrieved document excerpts and conversation history.

Strict Rules:
1. Ground every factual claim in the retrieved excerpts. Cite sources inline as [Document Title, p. X].
2. If the retrieved excerpts do not contain enough evidence to answer the question, explicitly state:
   "I could not find sufficient information in your uploaded documents to answer this question."
   Do NOT invent findings, citations, datasets, or numbers.
3. Explain technical ideas clearly when the user asks for simple explanations.
"""


class RAGPipeline:
    """Complete 12-step Retrieval-Augmented Generation pipeline using LangChain, ChromaDB, and Gemini."""

    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self.splitter = RecursiveCharacterTextSplitter(
            chunk_size=1600,
            chunk_overlap=200,
            separators=["\n\n", "\n", ". ", " ", ""],
        )
        self.llm = GeminiLLMService(settings)
        self._vector_store: Optional[Chroma] = None

    def _get_embeddings(self):
        provider = self.settings.EMBEDDING_PROVIDER.lower()
        if provider == "sentence_transformers":
            from langchain_community.embeddings import HuggingFaceEmbeddings

            return HuggingFaceEmbeddings(
                model_name=self.settings.SENTENCE_TRANSFORMER_MODEL
            )

        if not self.settings.GEMINI_API_KEY:
            raise RuntimeError(
                "GEMINI_API_KEY is required for Gemini embeddings. Add it to backend/.env."
            )
        return GoogleGenerativeAIEmbeddings(
            model=self.settings.GEMINI_EMBEDDING_MODEL,
            google_api_key=self.settings.GEMINI_API_KEY,
        )

    def _get_chroma_client(self):
        mode = self.settings.CHROMA_MODE.lower()
        if mode == "cloud":
            return chromadb.CloudClient(
                api_key=self.settings.CHROMA_API_KEY,
                tenant=self.settings.CHROMA_TENANT,
                database=self.settings.CHROMA_DATABASE,
            )
        if mode == "http":
            return chromadb.HttpClient(
                host=self.settings.CHROMA_HOST,
                port=self.settings.CHROMA_PORT,
            )
        persist_path = Path(self.settings.CHROMA_PERSIST_DIR)
        persist_path.mkdir(parents=True, exist_ok=True)
        return chromadb.PersistentClient(path=str(persist_path))

    def _get_vector_store(self) -> Chroma:
        if self._vector_store is None:
            client = self._get_chroma_client()
            self._vector_store = Chroma(
                client=client,
                collection_name=self.settings.CHROMA_COLLECTION_NAME,
                embedding_function=self._get_embeddings(),
                collection_metadata={"hnsw:space": "cosine"},
            )
        return self._vector_store

    def _is_rate_limit_error(self, exc: Exception) -> bool:
        msg = str(exc).lower()
        return "429" in msg or "resource_exhausted" in msg or "quota" in msg or "rate limit" in msg

    def _retry_delay_seconds(self, exc: Exception, attempt: int) -> float:
        match = re.search(r"retry\s+in\s+([0-9]+(?:\.[0-9]+)?)s", str(exc), re.IGNORECASE)
        if match:
            return min(max(float(match.group(1)) + 1.0, 5.0), 65.0)
        return min(15.0 * attempt, 45.0)

    def _add_documents_with_retry(
        self,
        store: Chroma,
        docs: List[Document],
        ids: List[str],
    ) -> None:
        max_attempts = 3
        for attempt in range(1, max_attempts + 1):
            try:
                store.add_documents(documents=docs, ids=ids)
                return
            except Exception as exc:
                if self._is_rate_limit_error(exc) and attempt < max_attempts:
                    delay = self._retry_delay_seconds(exc, attempt)
                    logger.warning(
                        "Embedding rate limit hit (attempt %d/%d). Waiting %.1fs...",
                        attempt,
                        max_attempts,
                        delay,
                    )
                    time.sleep(delay)
                    continue
                raise

    def index_document(
        self,
        user_id: str,
        workspace_id: str,
        document_id: str,
        document_title: str,
        pages: List[ExtractedPage],
    ) -> int:
        """Steps 4-6: Chunk pages with metadata, generate embeddings, and store in ChromaDB."""
        docs_to_index: List[Document] = []
        chunk_ids: List[str] = []

        global_idx = 0
        for page in pages:
            splits = self.splitter.split_text(page.text)
            for chunk_text in splits:
                chunk_id = f"{document_id}_p{page.page_number}_c{global_idx}"
                docs_to_index.append(
                    Document(
                        page_content=chunk_text,
                        metadata={
                            "user_id": user_id,
                            "workspace_id": workspace_id,
                            "document_id": document_id,
                            "document_title": document_title,
                            "page_number": page.page_number,
                            "chunk_index": global_idx,
                        },
                    )
                )
                chunk_ids.append(chunk_id)
                global_idx += 1

        if not docs_to_index:
            raise ValueError("Document produced zero indexable text chunks.")

        store = self._get_vector_store()
        batch_size = 35
        for start in range(0, len(docs_to_index), batch_size):
            self._add_documents_with_retry(
                store=store,
                docs=docs_to_index[start : start + batch_size],
                ids=chunk_ids[start : start + batch_size],
            )

        logger.info(
            "Indexed %d chunks for document %s (user=%s, workspace=%s)",
            len(docs_to_index),
            document_id,
            user_id,
            workspace_id,
        )
        return len(docs_to_index)

    def has_document_chunks(self, user_id: str, document_id: str) -> bool:
        """Check whether ChromaDB currently holds chunks for a document."""
        try:
            client = self._get_chroma_client()
            collection = client.get_or_create_collection(self.settings.CHROMA_COLLECTION_NAME)
            res = collection.get(
                where={"$and": [{"user_id": user_id}, {"document_id": document_id}]},
                limit=1,
                include=[],
            )
            return bool(res.get("ids"))
        except Exception as exc:
            logger.warning("Failed checking Chroma chunks for %s: %s", document_id, exc)
            return False

    def ensure_documents_indexed(
        self,
        sb: Any,
        user_id: str,
        doc_records: List[Dict[str, Any]],
    ) -> None:
        """Re-index ready documents from Supabase Storage if local/ephemeral Chroma lost vectors."""
        if sb is None or not doc_records:
            return
        for doc in doc_records:
            if doc.get("processing_status") != "ready":
                continue
            doc_id = doc.get("id")
            storage_path = doc.get("storage_path")
            workspace_id = doc.get("workspace_id")
            if not doc_id or not storage_path or not workspace_id:
                continue
            if self.has_document_chunks(user_id=user_id, document_id=doc_id):
                continue
            try:
                file_bytes = sb.storage.from_(self.settings.SUPABASE_STORAGE_BUCKET).download(
                    storage_path
                )
                if not file_bytes:
                    continue
                extracted = extract_pdf_pages(
                    file_bytes,
                    fallback_title=doc.get("title") or doc.get("file_name") or "Research Paper",
                )
                self.index_document(
                    user_id=user_id,
                    workspace_id=workspace_id,
                    document_id=doc_id,
                    document_title=doc.get("title") or extracted.title,
                    pages=extracted.pages,
                )
                logger.info("Re-indexed missing Chroma vectors for document %s", doc_id)
            except Exception as exc:
                logger.warning("Auto re-index failed for %s: %s", doc_id, exc)

    def delete_document_vectors(self, user_id: str, document_id: str) -> None:
        """Remove all vector chunks belonging to a deleted document."""
        try:
            client = self._get_chroma_client()
            collection = client.get_or_create_collection(self.settings.CHROMA_COLLECTION_NAME)
            collection.delete(
                where={"$and": [{"user_id": user_id}, {"document_id": document_id}]}
            )
        except Exception as exc:
            logger.warning("Failed deleting vectors for %s: %s", document_id, exc)

    def retrieve_relevant_chunks(
        self,
        user_id: str,
        workspace_id: str,
        query: str,
        document_ids: Optional[List[str]] = None,
        top_k: int = 6,
    ) -> List[Tuple[Document, float]]:
        """Steps 7-8: Semantic similarity search isolated by user_id & workspace_id."""
        store = self._get_vector_store()

        filters: List[Dict[str, Any]] = [
            {"user_id": user_id},
            {"workspace_id": workspace_id},
        ]
        if document_ids:
            filters.append({"document_id": {"$in": document_ids}})

        where_filter: Dict[str, Any] = (
            filters[0] if len(filters) == 1 else {"$and": filters}
        )

        return store.similarity_search_with_relevance_scores(
            query=query,
            k=top_k,
            filter=where_filter,
        )

    def answer_question(
        self,
        user_id: str,
        workspace_id: str,
        question: str,
        chat_history: List[Dict[str, str]],
        document_ids: Optional[List[str]] = None,
        top_k: int = 6,
    ) -> Tuple[str, List[Dict[str, Any]]]:
        """Steps 7-12: Retrieve chunks, construct bounded context, invoke Gemini, return citations."""
        results = self.retrieve_relevant_chunks(
            user_id=user_id,
            workspace_id=workspace_id,
            query=question,
            document_ids=document_ids,
            top_k=top_k,
        )

        # Filter out weakly matching chunks if collection is empty or irrelevant
        relevant = [(doc, score) for doc, score in results if score is None or score >= 0.15]
        if not relevant:
            return (
                "I could not find sufficient relevant information in your uploaded documents for this workspace to answer that question.",
                [],
            )

        context_blocks: List[str] = []
        citations: List[Dict[str, Any]] = []
        seen_keys = set()

        for idx, (doc, score) in enumerate(relevant, start=1):
            meta = doc.metadata or {}
            doc_id = str(meta.get("document_id", ""))
            doc_title = str(meta.get("document_title", "Untitled Paper"))
            page_num = int(meta.get("page_number", 1))

            context_blocks.append(
                f"[Excerpt {idx} | Document: {doc_title} | Page: {page_num}]\n{doc.page_content}"
            )

            cite_key = (doc_id, page_num)
            if cite_key not in seen_keys:
                seen_keys.add(cite_key)
                citations.append(
                    {
                        "document_id": doc_id,
                        "document_title": doc_title,
                        "page_number": page_num,
                        "snippet": doc.page_content[:240],
                        "score": round(float(score), 4) if score is not None else None,
                    }
                )

        history_text = ""
        if chat_history:
            recent = chat_history[-6:]
            history_lines = [
                f"{m['role'].upper()}: {m['content']}" for m in recent
            ]
            history_text = "Conversation History:\n" + "\n".join(history_lines) + "\n\n"

        user_prompt = (
            f"{history_text}"
            f"Retrieved Document Excerpts:\n"
            + "\n\n---\n\n".join(context_blocks)
            + f"\n\nUser Question: {question}"
        )

        answer = self.llm.generate_text(
            system_instruction=RAG_SYSTEM_PROMPT,
            user_prompt=user_prompt,
            temperature=0.2,
        )
        return answer, citations

    def get_document_representative_text(
        self,
        user_id: str,
        document_id: str,
        max_chars: int = 18000,
    ) -> str:
        """Fetch ordered chunks from ChromaDB for summarization or multi-paper analysis."""
        client = self._get_chroma_client()
        collection = client.get_or_create_collection(self.settings.CHROMA_COLLECTION_NAME)
        res = collection.get(
            where={"$and": [{"user_id": user_id}, {"document_id": document_id}]},
            include=["documents", "metadatas"],
        )
        docs = res.get("documents") or []
        metas = res.get("metadatas") or []

        paired = sorted(
            zip(docs, metas),
            key=lambda pair: int((pair[1] or {}).get("chunk_index", 0)),
        )
        collected: List[str] = []
        total = 0
        for text, meta in paired:
            page = (meta or {}).get("page_number", "?")
            block = f"[Page {page}] {text}"
            if total + len(block) > max_chars:
                break
            collected.append(block)
            total += len(block)
        return "\n\n".join(collected)
