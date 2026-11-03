#!/bin/sh
set -e

echo "=================================================="
echo "      Iniciando Cloud Control API Container       "
echo "=================================================="

# Se a URL do banco estiver configurada, aguarda o banco e roda as migrações
if [ -n "$DATABASE_URL" ]; then
    echo "==> Executando migrações do banco de dados (Alembic)..."
    alembic upgrade head
    echo "==> Migrações concluídas com sucesso!"
fi

echo "==> Iniciando aplicação FastAPI com Uvicorn..."
exec "$@"
