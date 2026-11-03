#!/usr/bin/env bash
# ==============================================================================
# Script de Instalação e Inicialização Automática da Cloud Control na VPS
# ==============================================================================
set -e

echo "=========================================================="
echo "    Deploy Automatizado da Cloud Control API em Produção   "
echo "=========================================================="

# 1. Definir Domínio Público
DOMAIN="${1:-}"
if [ -z "$DOMAIN" ]; then
    if [ -f .env ] && grep -q "^DOMAIN=" .env; then
        DOMAIN=$(grep "^DOMAIN=" .env | cut -d '=' -f2 | tr -d ' "' | tr -d '\r')
    fi
fi

if [ -z "$DOMAIN" ]; then
    read -rp "Informe o domínio público da sua Cloud (ex: douglaspaz.site): " DOMAIN
fi

if [ -z "$DOMAIN" ]; then
    echo "Erro: O domínio público é obrigatório para emissão do SSL da Let's Encrypt."
    exit 1
fi

echo "==> Configurando para o domínio: $DOMAIN"

# 2. Criar ou Atualizar o arquivo .env de Produção
if [ ! -f .env ]; then
    echo "==> Criando novo arquivo .env com credenciais seguras..."
    PG_PASS=$(openssl rand -hex 16)
    JWT_SECRET=$(openssl rand -hex 32)

    cat <<EOF > .env
DOMAIN=$DOMAIN
POSTGRES_USER=admin
POSTGRES_PASSWORD=$PG_PASS
POSTGRES_DB=cloud_control_api
JWT_SECRET_KEY=$JWT_SECRET
JWT_ALGORITHM=HS256
JWT_ACCESS_TOKEN_EXPIRE_MINUTES=1440
FRONTEND_DIST_PATH=/var/www/cloud-control-app
EOF
else
    # Garante que a linha DOMAIN esteja atualizada no .env existente
    if grep -q "^DOMAIN=" .env; then
        sed -i "s|^DOMAIN=.*|DOMAIN=$DOMAIN|g" .env
    else
        echo "DOMAIN=$DOMAIN" >> .env
    fi
fi

# 3. Atualizar o domínio no config do Headscale de produção
sed -i "s|server_url: https://.*|server_url: https://$DOMAIN:8443|g" docker/headscale/config.prod.yaml

# 4. Garantir diretório do Frontend
FRONT_DIR=$(grep "^FRONTEND_DIST_PATH=" .env | cut -d '=' -f2 | tr -d ' "' | tr -d '\r')
if [ -z "$FRONT_DIR" ]; then
    FRONT_DIR="/var/www/cloud-control-app"
fi
mkdir -p "$FRONT_DIR"

if [ ! -f "$FRONT_DIR/index.html" ]; then
    echo "==> Criando página de boas-vindas inicial para o Frontend..."
    cat <<EOF > "$FRONT_DIR/index.html"
<!DOCTYPE html>
<html lang="pt-BR">
<head>
  <meta charset="UTF-8">
  <title>Cloud Control API - Online</title>
  <style>
    body { background: #0f172a; color: #f8fafc; font-family: sans-serif; display: flex; align-items: center; justify-content: center; height: 100vh; margin: 0; }
    .box { text-align: center; border: 1px solid #334155; padding: 2rem 3rem; border-radius: 12px; background: #1e293b; }
    h1 { color: #38bdf8; margin-bottom: 0.5rem; }
    p { color: #94a3b8; }
  </style>
</head>
<body>
  <div class="box">
    <h1>Cloud Control está Online!</h1>
    <p>O backend e o SSL foram inicializados com sucesso.</p>
    <p>Suba os arquivos compilados do seu <code>cloud-control-app</code> em <code>$FRONT_DIR</code> para substituir esta tela.</p>
  </div>
</body>
</html>
EOF
fi

# 5. Subir o PostgreSQL e o Headscale
echo "==> Subindo Banco PostgreSQL e Servidor Headscale..."
docker compose -f docker-compose.prod.yml up -d db headscale

echo "==> Aguardando Headscale e Banco de Dados inicializarem..."
for i in {1..20}; do
    if docker exec cloud_prod_headscale headscale version >/dev/null 2>&1; then
        echo "==> Headscale pronto!"
        break
    fi
    sleep 1
done

# Criar usuário default no Headscale se não existir
docker exec cloud_prod_headscale headscale users create default 2>/dev/null || true

# 6. Gerar Chave da API do Headscale
echo "==> Gerando chave de API administrativa do Headscale..."
API_KEY=$(docker exec cloud_prod_headscale headscale apikeys create --expiration 365d | tail -n 1 | tr -d '\r')

if grep -q "^HEADSCALE_API_KEY=" .env; then
    sed -i "s|^HEADSCALE_API_KEY=.*|HEADSCALE_API_KEY=$API_KEY|g" .env
else
    echo "HEADSCALE_API_KEY=$API_KEY" >> .env
fi
echo "==> Chave de API configurada no .env com sucesso."

# 7. Subir a API FastAPI e o Caddy (com build e migrações automáticas)
echo "==> Construindo e iniciando Cloud Control API e Caddy Reverse Proxy..."
docker compose -f docker-compose.prod.yml up -d --build api caddy

echo "==> Aguardando Caddy emitir certificados SSL via Let's Encrypt..."
sleep 5

echo "=========================================================="
echo "          Cloud de Produção Implantada com Sucesso!       "
echo "=========================================================="
echo "• Portal Web (Frontend): https://$DOMAIN"
echo "• API REST da Cloud:     https://$DOMAIN/api"
echo "• Healthcheck da API:    https://$DOMAIN/api/health"
echo "• Headscale VPN Server:  https://$DOMAIN:8443"
echo "• STUN Relay (UDP):      $DOMAIN:3478"
echo "=========================================================="
echo "Status dos containers:"
docker compose -f docker-compose.prod.yml ps
echo "=========================================================="
echo "Próximos passos:"
echo "1. No Proxmox: aponte o agente para wss://$DOMAIN/api/ws/agent"
echo "2. No Cliente: configure CLOUD_API_URL=https://$DOMAIN/api"
echo "=========================================================="

