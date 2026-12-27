# Imagen del agente de issues: Python (Aider) + gh + Go + dependencias de raylib.
# El modelo NO corre aca: Aider le habla al proxy de 4Geeks por HTTPS.
FROM python:3.12-bookworm

ARG TARGETARCH
# Misma version que go.mod del repo (el CI usa go-version-file: go.mod).
ARG GO_VERSION=1.25.6

# gh CLI desde el repo oficial de GitHub (igual que la imagen del watcher)
RUN apt-get update \
 && apt-get install -y --no-install-recommends ca-certificates curl tzdata git \
 && mkdir -p -m 755 /etc/apt/keyrings \
 && curl -fsSL https://cli.github.com/packages/githubcli-archive-keyring.gpg -o /etc/apt/keyrings/githubcli-archive-keyring.gpg \
 && chmod go+r /etc/apt/keyrings/githubcli-archive-keyring.gpg \
 && echo "deb [arch=$(dpkg --print-architecture) signed-by=/etc/apt/keyrings/githubcli-archive-keyring.gpg] https://cli.github.com/packages stable main" > /etc/apt/sources.list.d/github-cli.list \
 && apt-get update \
 && apt-get install -y --no-install-recommends gh \
 # Dependencias de raylib en Linux: las mismas que instala .github/workflows/ci.yml,
 # mas xvfb y el driver por software para el smoke test (pr-screenshots.yml).
 && apt-get install -y --no-install-recommends \
      libgl1-mesa-dev libxi-dev libxcursor-dev libxrandr-dev \
      libxinerama-dev libwayland-dev libxkbcommon-dev \
      xvfb xauth libgl1-mesa-dri \
 # r13: el agente saca solo las capturas del PR con xvfb-run + go run ./cmd/hudshot,
 # asi que necesita xvfb, xauth y el driver GL por software (libgl1-mesa-dri), ya instalados arriba.
 # g++: el repo compila un puente en C++ (pkg/engine/collision/vhacd/bridge.cpp) con CGO.
      g++ pkg-config \
 && rm -rf /var/lib/apt/lists/*

RUN curl -fsSL "https://go.dev/dl/go${GO_VERSION}.linux-${TARGETARCH}.tar.gz" -o /tmp/go.tgz \
 && tar -C /usr/local -xzf /tmp/go.tgz && rm /tmp/go.tgz

RUN pip install --no-cache-dir aider-chat==0.86.2

# Trazas opcionales hacia Arize Phoenix (ver guachiman_agent/trazas.py).
# arize-phoenix-otel configura OpenTelemetry; el instrumentador de litellm registra cada
# llamada al LLM que hace Aider. Son livianas: NO instalamos el servidor de Phoenix aca
# (ese corre en su propio contenedor). Si no se usan, no se importan.
RUN pip install --no-cache-dir arize-phoenix-otel==0.17.4 openinference-instrumentation-litellm==0.1.65

ENV TZ=America/Argentina/Buenos_Aires \
    DATA_DIR=/data \
    PYTHONUNBUFFERED=1 \
    PATH=/usr/local/go/bin:/home/agente/go/bin:$PATH \
    GOPATH=/data/agent/gopath \
    GOCACHE=/data/agent/gocache \
    CGO_ENABLED=1 \
    LIBGL_ALWAYS_SOFTWARE=1 \
    GOTOOLCHAIN=local

WORKDIR /app
COPY agent.py /app/agent.py
COPY guachiman_agent /app/guachiman_agent
RUN mkdir -p /data/agent && useradd -m agente && chown -R agente /data
USER agente

# Sin argumentos queda en loop; los flags (--once, --dry-run, ...) se pasan al final.
ENTRYPOINT ["python", "/app/agent.py"]
