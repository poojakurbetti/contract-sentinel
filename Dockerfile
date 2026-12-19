# ContractSentinel CLI as a container: lets Java, Go, JavaScript, .NET, Ruby... teams use
# the kit without installing Python.
#
#   docker build -t contractsentinel .
#   docker run --rm -v "$PWD:/work" contractsentinel lint contracts/
#   docker run --rm -v "$PWD:/work" --network host contractsentinel verify contracts/web.yaml --base-url http://localhost:8080
#   docker run --rm -p 9292:9292 -v cg-data:/data contractsentinel broker serve --host 0.0.0.0 --db /data/broker.db
FROM python:3.12-slim

LABEL org.opencontainers.image.title="contractsentinel" \
      org.opencontainers.image.description="Open-source contract testing kit (CLI, mock server, broker, MCP server)" \
      org.opencontainers.image.source="https://github.com/poojakurbetti/contract-sentinel" \
      org.opencontainers.image.licenses="MIT"

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

WORKDIR /opt/contractsentinel
COPY pyproject.toml README.md LICENSE ./
COPY src ./src
RUN pip install . && useradd --create-home --uid 10001 contractsentinel && mkdir -p /data /work \
    && chown contractsentinel /data /work

USER contractsentinel
WORKDIR /work
EXPOSE 9292
ENTRYPOINT ["contractsentinel"]
CMD ["--help"]
