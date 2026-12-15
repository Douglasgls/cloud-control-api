# Imagem oficial do uv com Python 3.13 (Debian Bookworm Slim)
FROM ghcr.io/astral-sh/uv:python3.13-bookworm-slim

WORKDIR /app

# Otimizações de compilação e logs em tempo real
ENV UV_COMPILE_BYTECODE=1
ENV UV_LINK_MODE=copy
ENV PYTHONUNBUFFERED=1

# Instala curl para healthchecks do container (se necessário)
RUN apt-get update && apt-get install -y --no-install-recommends curl && rm -rf /var/lib/apt/lists/*

# 1. Copia apenas os arquivos de dependência (aproveita cache de build do Docker)
COPY pyproject.toml uv.lock ./

# Instala as dependências de produção sem instalar o projeto ainda
RUN uv sync --frozen --no-install-project --no-dev

# 2. Copia o código-fonte, migrações e arquivos de inicialização
COPY app/ ./app/
COPY migrations/ ./migrations/
COPY alembic.ini ./
COPY entrypoint.sh ./

RUN chmod +x ./entrypoint.sh \
    && useradd --create-home --shell /bin/sh appuser \
    && chown -R appuser:appuser /app

# Garante que os executáveis do ambiente virtual fiquem disponíveis globalmente
ENV PATH="/app/.venv/bin:$PATH"

USER appuser

EXPOSE 8000

ENTRYPOINT ["./entrypoint.sh"]
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000"]
