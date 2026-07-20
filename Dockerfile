# syntax=docker/dockerfile:1

##############################################################################
# Builder: install the package and its dependencies into an isolated venv.
##############################################################################
FROM python:3.11-slim AS builder

# uv gives us fast, reproducible installs.
COPY --from=ghcr.io/astral-sh/uv:latest /uv /usr/local/bin/uv

ENV UV_LINK_MODE=copy \
    UV_COMPILE_BYTECODE=1 \
    VIRTUAL_ENV=/opt/venv \
    PATH=/opt/venv/bin:$PATH

RUN uv venv /opt/venv

WORKDIR /build

# Install pinned dependencies first so this layer is cached across code changes.
COPY requirements.txt ./
RUN uv pip install -r requirements.txt

# Install the package itself (no deps: they are already resolved above).
COPY pyproject.toml README.md ./
COPY src ./src
RUN uv pip install --no-deps .

##############################################################################
# Runtime: minimal image with just the venv and a non-root user.
##############################################################################
FROM python:3.11-slim AS runtime

# tini reaps zombies and forwards SIGTERM/SIGINT for clean daemon shutdown.
RUN apt-get update \
    && apt-get install -y --no-install-recommends tini \
    && rm -rf /var/lib/apt/lists/*

# Non-root user; its home holds the mounted config/state/session directory.
RUN useradd --create-home --uid 1000 appuser

COPY --from=builder /opt/venv /opt/venv

ENV VIRTUAL_ENV=/opt/venv \
    PATH=/opt/venv/bin:$PATH \
    PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1

# Config, state DB and Telegram session all default to ~/.config/evening-telegram;
# generated editions default to ~/evening-telegram. Pre-create and hand to appuser
# so bind/named mounts inherit sane ownership.
RUN mkdir -p /home/appuser/.config/evening-telegram /home/appuser/evening-telegram \
    && chown -R appuser:appuser /home/appuser

USER appuser
WORKDIR /home/appuser

VOLUME ["/home/appuser/.config/evening-telegram", "/home/appuser/evening-telegram"]

ENTRYPOINT ["tini", "--", "evening-telegram"]
CMD ["daemon"]
