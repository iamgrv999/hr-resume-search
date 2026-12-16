# One image for both parts of the app: the API (port 8001) and the HR screen (port 8501).
# docker-compose.yml starts it twice with different commands.
FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    HF_HOME=/opt/hf-cache \
    DATA_DIR=/data

WORKDIR /app

# LibreOffice (Writer only) turns CVs into PDF for viewing in the browser.
RUN apt-get update && apt-get install -y --no-install-recommends libreoffice-writer fonts-crosextra-carlito \
    && rm -rf /var/lib/apt/lists/*

# CPU-only PyTorch first, so sentence-transformers does not pull the 2+ GB CUDA build.
COPY requirements.txt .
RUN pip install --index-url https://download.pytorch.org/whl/cpu torch \
    && pip install -r requirements.txt

# Download the embedding model and the OCR models at build time, so the server needs no internet at runtime.
RUN python -c "from sentence_transformers import SentenceTransformer; SentenceTransformer('BAAI/bge-small-en-v1.5', device='cpu')" \
    && python -c "from rapidocr import RapidOCR; RapidOCR()"

COPY . .

EXPOSE 8001 8501
CMD ["python", "-m", "uvicorn", "backend.main:app", "--host", "0.0.0.0", "--port", "8001"]
