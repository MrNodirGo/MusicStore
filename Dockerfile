FROM python:3.11-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    PORT=10000 \
    EPHEMERAL_STORAGE=1

WORKDIR /app

# ffmpeg/ffprobe are required for audio extraction, effects and recognition snippets.
RUN apt-get update \
    && apt-get install -y --no-install-recommends ffmpeg ca-certificates \
    && rm -rf /var/lib/apt/lists/*

COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt

# Application modules only (secrets come from Render environment variables).
COPY bot.py config.py keyboards.py music.py texts.py ./

# Writable cache directory for a non-root runtime user.
RUN useradd --create-home --uid 1000 appuser \
    && mkdir -p /app/cache \
    && chown -R appuser:appuser /app
USER appuser

# Render injects PORT at runtime (default 10000); the aiohttp health server
# binds 0.0.0.0:$PORT and answers GET / and GET /health with 200 OK.
EXPOSE 10000

CMD ["python", "bot.py"]
