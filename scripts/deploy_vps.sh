#!/usr/bin/env bash
set -e

echo "=========================================="
echo "    Iniciando Deploy da Cloud Control API "
echo "=========================================="

# 1. Puxar as últimas alterações do repositório
echo "==> Puxando últimas alterações do Git..."
git pull origin main

# 2. Se o serviço antigo do systemd estiver rodando, para e desabilita para liberar a porta 8000
if systemctl is-active --quiet cloud-control.service; then
    echo "==> Parando serviço antigo do systemd (cloud-control.service)..."
    sudo systemctl stop cloud-control.service
    sudo systemctl disable cloud-control.service
fi

# 3. Fazer o build e subir o container Docker
echo "==> Construindo e iniciando o container Docker..."
docker compose -f docker-compose.prod.yml up -d --build

# 4. Limpar imagens antigas sem tag (dangling) para economizar disco na VPS
echo "==> Limpando imagens antigas para poupar espaço em disco..."
docker image prune -f

# 5. Exibir status e logs recentes
echo "=========================================="
echo " Deploy finalizado! Verificando container:"
echo "=========================================="
docker ps -f name=cloud_control_api
echo ""
echo "Últimos logs da aplicação:"
docker logs --tail 20 cloud_control_api
