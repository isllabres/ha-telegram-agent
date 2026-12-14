# Imagen multi-arquitectura (amd64/aarch64). Debian slim en vez de Alpine porque
# claude-agent-sdk incluye el binario de Claude Code compilado para glibc.
FROM python:3.13-slim

ENV PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    DISABLE_AUTOUPDATER=1 \
    CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC=1

WORKDIR /app
COPY requirements.txt .
RUN pip install -r requirements.txt

COPY ha_agent/ ./ha_agent/

CMD ["python", "-m", "ha_agent"]
