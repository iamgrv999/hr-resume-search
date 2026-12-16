import os
from pathlib import Path

from dotenv import load_dotenv


PROJECT_ROOT = Path(__file__).resolve().parent.parent
load_dotenv(PROJECT_ROOT / ".env")

os.environ.setdefault("HF_HUB_DISABLE_SYMLINKS_WARNING", "1")

# Database, uploaded files and vectors live here; the taxonomy always comes from the project.
DATA_DIR = Path(os.getenv("DATA_DIR", str(PROJECT_ROOT / "data")))
TAXONOMY_PATH = PROJECT_ROOT / "data" / "taxonomy"

EMBEDDING_MODEL = os.getenv("EMBEDDING_MODEL", "BAAI/bge-small-en-v1.5")
# bge models expect this instruction in front of search queries (not documents).
EMBEDDING_QUERY_PREFIX = os.getenv(
    "EMBEDDING_QUERY_PREFIX",
    "Represent this sentence for searching relevant passages: " if "bge" in EMBEDDING_MODEL.lower() else "",
)

# AI for reading CVs and queries. LLM_PROVIDER: "gemini" (Google Gemini API, paid key) or "ollama" (local model).
# Default: gemini when GEMINI_API_KEY is set, otherwise ollama. LLM_FALLBACK=ollama uses Ollama when Gemini fails;
# leave it empty (or "none") on a server without Ollama.
GEMINI_API_KEY = os.getenv("GEMINI_API_KEY", "").strip()
LLM_PROVIDER = os.getenv("LLM_PROVIDER", "gemini" if GEMINI_API_KEY else "ollama").strip().lower()
LLM_FALLBACK = os.getenv("LLM_FALLBACK", "").strip().lower()
GEMINI_MODEL = os.getenv("GEMINI_MODEL", "gemini-3.5-flash-lite")
GEMINI_TIMEOUT = float(os.getenv("GEMINI_TIMEOUT", "120"))
# minimal / low / medium / high; empty = the model's default
GEMINI_THINKING_LEVEL = os.getenv("GEMINI_THINKING_LEVEL", "minimal").strip()
GEMINI_THINKING_HEADROOM = int(os.getenv("GEMINI_THINKING_HEADROOM", "1024"))
# 1 = hide email, phone, address, date of birth and ID numbers in CV text before it is sent to a cloud AI
LLM_MASK_PERSONAL = os.getenv("LLM_MASK_PERSONAL", "1") != "0"

OLLAMA_HOST = os.getenv("OLLAMA_HOST", "http://127.0.0.1:11434")
OLLAMA_MODEL = os.getenv("OLLAMA_MODEL", "qwen2.5:3b-instruct")
OLLAMA_TIMEOUT = float(os.getenv("OLLAMA_TIMEOUT", "900"))
QUERY_LLM_TIMEOUT = float(os.getenv("QUERY_LLM_TIMEOUT", "120"))
OLLAMA_NUM_CTX = int(os.getenv("OLLAMA_NUM_CTX", "8192"))

START_WORKER = os.getenv("START_WORKER", "1") != "0"
