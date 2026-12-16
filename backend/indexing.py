import re
from functools import lru_cache

import chromadb
from sentence_transformers import SentenceTransformer

from backend import config, database
from backend.document_extraction import split_sections


MAX_CHUNK_CHARS = 800  # ~200 tokens: well inside bge-small's 512-token window


@lru_cache(maxsize=1)
def _model() -> SentenceTransformer:
    return SentenceTransformer(config.EMBEDDING_MODEL, device="cpu")


@lru_cache(maxsize=1)
def _collection():
    client = chromadb.PersistentClient(path=str(database.CHROMA_PATH))
    # One collection per embedding model, so switching models never mixes vector sizes.
    slug = re.sub(r"[^a-zA-Z0-9]+", "_", config.EMBEDDING_MODEL).strip("_").lower()[:40]
    return client.get_or_create_collection(name=f"resumes_{slug}", metadata={"hnsw:space": "cosine"})


def _split_long(text: str, max_chars: int) -> list[str]:
    chunks, current = [], ""
    for line in (re.sub(r"\s+", " ", part).strip() for part in text.splitlines()):
        if not line:
            continue
        while len(line) > max_chars:
            cut = line.rfind(" ", 0, max_chars)
            cut = cut if cut > max_chars // 2 else max_chars
            if current:
                chunks.append(current)
                current = ""
            chunks.append(line[:cut])
            line = line[cut:].strip()
        if current and len(current) + len(line) + 1 > max_chars:
            chunks.append(current)
            current = line
        else:
            current = f"{current} {line}".strip()
    if current:
        chunks.append(current)
    return chunks


def build_chunks(text: str, profile_summary: str = "") -> list[tuple[str, str]]:
    """[(section, chunk text)] - each chunk is prefixed with its section name for context."""
    chunks = []
    if profile_summary:
        chunks.append(("profile", profile_summary[:MAX_CHUNK_CHARS * 2]))
    for section, body in split_sections(text):
        if section == "personal":
            continue
        label = section.capitalize()
        for piece in _split_long(body, MAX_CHUNK_CHARS - len(label) - 2):
            chunks.append((section, f"{label}: {piece}"))
    return chunks


def profile_summary_text(profile: dict, experiences: list[dict]) -> str:
    parts = []
    if profile.get("current_title"):
        parts.append(f"{profile['current_title']} at {profile.get('current_company') or ''}".strip())
    if profile.get("total_exp_years"):
        parts.append(f"{profile['total_exp_years']} years experience")
    if profile.get("sectors"):
        parts.append("Sectors: " + ", ".join(s["label"] for s in profile["sectors"][:4]))
    if profile.get("expertise"):
        parts.append("Expertise: " + ", ".join(profile["expertise"]))
    roles = [f"{e['title']} ({e['company']})" for e in experiences[:5] if e.get("title")]
    if roles:
        parts.append("Roles: " + "; ".join(roles))
    if profile.get("summary"):
        parts.append(profile["summary"])
    return ". ".join(parts)


def index_resume(resume_id: str, filename: str, file_hash: str, text: str, profile_summary: str = "") -> None:
    delete_resume_vectors(resume_id)
    chunks = build_chunks(text, profile_summary)
    if not chunks:
        return
    embeddings = _model().encode(
        [chunk for _, chunk in chunks],
        convert_to_numpy=True,
        normalize_embeddings=True,
        show_progress_bar=False,
    ).tolist()
    _collection().add(
        ids=[f"{resume_id}:{index}" for index in range(len(chunks))],
        documents=[chunk for _, chunk in chunks],
        embeddings=embeddings,
        metadatas=[
            {"resume_id": resume_id, "filename": filename, "sha256": file_hash, "chunk_index": index, "section": section}
            for index, (section, _) in enumerate(chunks)
        ],
    )


def delete_resume_vectors(resume_id: str) -> None:
    _collection().delete(where={"resume_id": resume_id})


def vector_search(query: str, n_chunks: int = 300) -> dict[str, dict]:
    """{resume_id: {'similarity': best cosine similarity, 'chunk': best matching chunk}}."""
    collection = _collection()
    count = collection.count()
    if not count or not query.strip():
        return {}
    embedding = _model().encode(
        [config.EMBEDDING_QUERY_PREFIX + query[:2000]], convert_to_numpy=True, normalize_embeddings=True,
        show_progress_bar=False,
    ).tolist()
    result = collection.query(query_embeddings=embedding, n_results=min(n_chunks, count),
                              include=["documents", "metadatas", "distances"])
    best: dict[str, dict] = {}
    for document, metadata, distance in zip(result["documents"][0], result["metadatas"][0], result["distances"][0]):
        similarity = 1 - distance
        resume_id = metadata["resume_id"]
        if resume_id not in best or similarity > best[resume_id]["similarity"]:
            best[resume_id] = {"similarity": similarity, "chunk": document}
    return best
