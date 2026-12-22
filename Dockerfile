FROM python:3.13-slim
RUN apt-get update && apt-get install -y --no-install-recommends ffmpeg libopus0 \
    && rm -rf /var/lib/apt/lists/*
COPY --from=denoland/deno:bin /deno /usr/local/bin/deno
RUN useradd --create-home --uid 1000 bot
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY bot.py .
ENV PYTHONUNBUFFERED=1 HOME=/home/bot DATA_DIR=/app/data
# fix ownership of the data folder, then drop root
CMD ["sh", "-c", "mkdir -p data && chown -R bot:bot data && exec setpriv --reuid=bot --regid=bot --init-groups python bot.py"]
