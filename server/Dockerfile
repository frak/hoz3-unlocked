FROM ghcr.io/astral-sh/uv:python3.14-bookworm-slim

WORKDIR /app

# Already present (Priority: required), pinned because naive local time makes
# the tz database load-bearing.
RUN apt-get update \
    && apt-get install -y --no-install-recommends tzdata \
    && rm -rf /var/lib/apt/lists/*

# Locked, so a rebuild next season installs the versions this was tested with.
COPY pyproject.toml uv.lock ./
COPY hozelock/ ./hozelock/
RUN uv sync --locked --no-dev

# The hub connects to hoz3.com on port 80; map this wherever it is deployed.
EXPOSE 80
CMD ["uv", "run", "hozelock-server", "/config/config.yaml"]
