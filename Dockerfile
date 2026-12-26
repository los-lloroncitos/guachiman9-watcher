FROM python:3.12-slim

# gh CLI desde el repo oficial de GitHub
RUN apt-get update \
 && apt-get install -y --no-install-recommends ca-certificates curl tzdata \
 && mkdir -p -m 755 /etc/apt/keyrings \
 && curl -fsSL https://cli.github.com/packages/githubcli-archive-keyring.gpg -o /etc/apt/keyrings/githubcli-archive-keyring.gpg \
 && chmod go+r /etc/apt/keyrings/githubcli-archive-keyring.gpg \
 && echo "deb [arch=$(dpkg --print-architecture) signed-by=/etc/apt/keyrings/githubcli-archive-keyring.gpg] https://cli.github.com/packages stable main" > /etc/apt/sources.list.d/github-cli.list \
 && apt-get update \
 && apt-get install -y --no-install-recommends gh \
 && rm -rf /var/lib/apt/lists/*

ENV TZ=America/Argentina/Buenos_Aires \
    DATA_DIR=/data \
    PYTHONUNBUFFERED=1

WORKDIR /app
COPY watcher.py /app/watcher.py
RUN mkdir -p /data && useradd -m watcher && chown watcher /data
USER watcher

ENTRYPOINT ["python", "/app/watcher.py"]
