FROM python:3.11-slim

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
RUN apt-get update \
    && apt-get install -y --no-install-recommends ffmpeg \
    && rm -rf /var/lib/apt/lists/*

COPY . .

RUN useradd --uid 1000 --no-create-home --shell /usr/sbin/nologin app \
    && mkdir -p /app/data \
    && chown -R app:app /app \
    && chmod 755 /app/entrypoint.sh

ENV PYTHONUNBUFFERED=1

# Start as root so the entrypoint can chown a root-owned bind mount, then drop
# to uid 1000. PID 1 after exec is still the poller.
ENTRYPOINT ["sh", "/app/entrypoint.sh"]

# The bot has no HTTP port. While the container is up, PID 1 is the poller.
HEALTHCHECK --interval=30s --timeout=5s --start-period=30s --retries=3 \
    CMD python -c "import os; os.kill(1, 0)"

CMD ["python", "main.py"]
