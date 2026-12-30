FROM ghcr.io/astral-sh/uv:0.13.13-python3.12-trixie-slim@sha256:0a3b18a4117230da642cf79ce47ce594e8e1f3e281b8f1fdd2222b8bc827c649 AS build
WORKDIR /opt/registry
COPY pyproject.toml uv.lock README.md ./
COPY src src
RUN uv sync --locked --no-dev --no-editable --no-cache --no-python-downloads

FROM python:3.12-slim-trixie@sha256:df5f432ededef71dda688441d1e57f631b2427541ac6cce5cf65da41745d3f76
RUN apt-get update && apt-get install -y --no-install-recommends git ca-certificates \
    && rm -rf /var/lib/apt/lists/*
COPY --from=build /opt/registry/.venv /opt/registry/.venv
COPY integration /opt/registry/integration
LABEL org.opencontainers.image.source="https://github.com/Smithplates/rusty-smithy-registry-impl"
WORKDIR /catalog
USER 65534:65534
ENTRYPOINT ["/opt/registry/.venv/bin/python", "-I", "-B", "-m"]
CMD ["registry_tools.indexes", "--check"]
