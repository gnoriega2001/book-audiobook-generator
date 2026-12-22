FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PORT=8080

# Install ffmpeg for audio packaging and create non-root user
RUN apt-get update && apt-get install -y --no-install-recommends ffmpeg \
    && rm -rf /var/lib/apt/lists/* \
    && useradd --create-home --shell /bin/bash appuser

WORKDIR /app

COPY pyproject.toml README.md ./
COPY book_studio_agent ./book_studio_agent
COPY backend ./backend
COPY frontend ./frontend

RUN pip install --no-cache-dir .

USER appuser
EXPOSE 8080

CMD ["uvicorn", "backend.fastapi_app:app", "--host", "0.0.0.0", "--port", "8080"]
