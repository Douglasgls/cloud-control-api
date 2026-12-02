#!/usr/bin/env bash
# ==============================================================================
# Script de Instalação e Inicialização Automática da Cloud Control na VPS (Turnkey)
# Execução: ./scripts/setup_vps_production.sh <seu-dominio.com>
# ==============================================================================
set -e

echo "=========================================================="
echo "    Deploy Automatizado da Cloud Control API em Produção   "
echo "=========================================================="

# 0. Verificar se o script está rodando em ambiente Linux com suporte a sudo/root
if [ "$EUID" -ne 0 ] && ! command -v sudo >/dev/null 2>&1; then
    echo "Erro: Este script precisa ser executado como root ou com um usuário com acesso ao sudo."
    exit 1
fi

SUDO_CMD=""
if [ "$EUID" -ne 0 ]; then
    SUDO_CMD="sudo"
fi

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

echo "==> Configurando Cloud para o domínio: $DOMAIN (e vpn.$DOMAIN)"

# 2. Instalação Automática do Docker e Docker Compose (se não existirem)
if ! command -v docker >/dev/null 2>&1 || ! docker compose version >/dev/null 2>&1; then
    echo "==> Docker ou Docker Compose não encontrados. Instalando automaticamente..."
    $SUDO_CMD apt-get update
    $SUDO_CMD apt-get install -y ca-certificates curl gnupg git openssl

    $SUDO_CMD install -m 0755 -d /etc/apt/keyrings
    curl -fsSL https://download.docker.com/linux/debian/gpg | $SUDO_CMD gpg --dearmor -o /etc/apt/keyrings/docker.gpg || true
    $SUDO_CMD chmod a+r /etc/apt/keyrings/docker.gpg

    echo \
      "deb [arch=$(dpkg --print-architecture) signed-by=/etc/apt/keyrings/docker.gpg] https://download.docker.com/linux/debian \
      $(. /etc/os-release && echo "$VERSION_CODENAME") stable" | \
      $SUDO_CMD tee /etc/apt/sources.list.d/docker.list > /dev/null

    $SUDO_CMD apt-get update
    $SUDO_CMD apt-get install -y docker-ce docker-ce-cli containerd.io docker-buildx-plugin docker-compose-plugin

    # Permitir usuário atual rodar docker sem sudo (se não for root)
    if [ -n "$SUDO_USER" ]; then
        $SUDO_CMD usermod -aG docker "$SUDO_USER" || true
    elif [ "$USER" != "root" ]; then
        $SUDO_CMD usermod -aG docker "$USER" || true
    fi
    echo "==> Docker e Docker Compose instalados com sucesso!"
fi

# Definir comando Docker (usa sudo caso o usuário atual ainda não tenha permissão no socket nesta sessão)
if docker info >/dev/null 2>&1; then
    DOCKER_CMD="docker"
else
    DOCKER_CMD="$SUDO_CMD docker"
fi

# 3. Configuração do Firewall (UFW) se instalado
if command -v ufw >/dev/null 2>&1 && $SUDO_CMD ufw status | grep -q "Status: active"; then
    echo "==> Configurando regras de firewall UFW..."
    $SUDO_CMD ufw allow 22/tcp comment 'SSH' || true
    $SUDO_CMD ufw allow 80/tcp comment 'HTTP ACME Let Encrypt' || true
    $SUDO_CMD ufw allow 443/tcp comment 'HTTPS Caddy Web/API/Headscale' || true
    $SUDO_CMD ufw allow 3478/udp comment 'Headscale STUN NAT Traversal' || true
    echo "==> Portas 22, 80, 443 (TCP) e 3478 (UDP) liberadas no UFW."
fi

# 4. Criar ou Atualizar o arquivo .env de Produção AUTOMATICAMENTE (sem edição manual!)
if [ ! -f .env ]; then
    echo "==> Gerando arquivo .env automaticamente com chaves seguras..."
    PG_PASS=$(openssl rand -hex 16)
    JWT_SECRET=$(openssl rand -hex 32)

    cat <<EOF > .env
ENVIRONMENT=production
DOMAIN=$DOMAIN

POSTGRES_USER=admin
POSTGRES_PASSWORD=$PG_PASS
POSTGRES_DB=cloud_control_api

JWT_SECRET_KEY=$JWT_SECRET
JWT_ALGORITHM=HS256
JWT_ACCESS_TOKEN_EXPIRE_MINUTES=1440

FRONTEND_DIST_PATH=/var/www/cloud-control-app

HEADSCALE_URL=http://headscale:8080
HEADSCALE_PUBLIC_URL=https://vpn.$DOMAIN
HEADSCALE_API_KEY=
HEADSCALE_TIMEOUT=10
EOF
    echo "==> Arquivo .env gerado com sucesso (senhas e JWT_SECRET gerados aleatoriamente)."
else
    echo "==> Atualizando domínio no .env existente..."
    if grep -q "^DOMAIN=" .env; then
        sed -i "s|^DOMAIN=.*|DOMAIN=$DOMAIN|g" .env
    else
        echo "DOMAIN=$DOMAIN" >> .env
    fi

    if grep -q "^HEADSCALE_PUBLIC_URL=" .env; then
        sed -i "s|^HEADSCALE_PUBLIC_URL=.*|HEADSCALE_PUBLIC_URL=https://vpn.$DOMAIN|g" .env
    fi
fi

# 5. Atualizar configuração do Headscale
if [ -f docker/headscale/config.prod.yaml ]; then
    sed -i "s|server_url: https://.*|server_url: https://vpn.$DOMAIN|g" docker/headscale/config.prod.yaml
fi

# 6. Preparar diretório do Frontend
FRONT_DIR="/var/www/cloud-control-app"
$SUDO_CMD mkdir -p "$FRONT_DIR"
$SUDO_CMD chmod 755 "$FRONT_DIR"

if [ ! -f "$FRONT_DIR/index.html" ]; then
    echo "==> Criando página inicial de status para o Frontend..."
    $SUDO_CMD tee "$FRONT_DIR/index.html" > /dev/null <<EOF
<!DOCTYPE html>
<html lang="pt-BR">
<head>
  <meta charset="UTF-8">
  <title>Cloud Control - Online</title>
  <style>
    body { background: #0f172a; color: #f8fafc; font-family: sans-serif; display: flex; align-items: center; justify-content: center; height: 100vh; margin: 0; }
    .box { text-align: center; border: 1px solid #334155; padding: 2rem 3rem; border-radius: 12px; background: #1e293b; max-width: 500px; }
    h1 { color: #38bdf8; margin-bottom: 0.5rem; }
    p { color: #94a3b8; line-height: 1.5; }
    .pill { display: inline-block; background: #065f46; color: #34d399; padding: 0.25rem 0.75rem; border-radius: 9999px; font-weight: bold; margin-bottom: 1rem; }
  </style>
</head>
<body>
  <div class="box">
    <div class="pill">● Sistema Operacional</div>
    <h1>Cloud Control está Online!</h1>
    <p>A API REST, o banco PostgreSQL, o Headscale VPN e os certificados SSL oficiais da Let's Encrypt foram ativados com sucesso.</p>
    <p>Copie os arquivos compilados (<code>dist/</code>) do seu aplicativo para <code>$FRONT_DIR</code> para habilitar o painel completo.</p>
  </div>
</body>
</html>
EOF
fi

# 7. Subir Banco de Dados e Headscale
echo "==> Subindo Banco PostgreSQL e Servidor Headscale..."
$DOCKER_CMD compose -f docker-compose.prod.yml up -d db headscale

echo "==> Aguardando Headscale e Banco ficarem saudáveis..."
HEADSCALE_READY=false
for i in {1..30}; do
    if $DOCKER_CMD exec cloud_prod_headscale headscale version >/dev/null 2>&1; then
        echo "==> Headscale pronto!"
        HEADSCALE_READY=true
        break
    fi
    sleep 1
done

if [ "$HEADSCALE_READY" != "true" ]; then
    echo "Erro: Headscale não respondeu dentro do tempo esperado."
    $DOCKER_CMD compose -f docker-compose.prod.yml ps
    exit 1
fi

# Criar usuário default no Headscale se não existir
$DOCKER_CMD exec cloud_prod_headscale headscale users create default 2>/dev/null || true

# 8. Gerar Chave da API do Headscale e salvar no .env
echo "==> Gerando chave de API administrativa do Headscale..."
API_KEY=$($DOCKER_CMD exec cloud_prod_headscale headscale apikeys create --expiration 365d | tail -n 1 | tr -d '\r')

if grep -q "^HEADSCALE_API_KEY=" .env; then
    sed -i "s|^HEADSCALE_API_KEY=.*|HEADSCALE_API_KEY=$API_KEY|g" .env
else
    echo "HEADSCALE_API_KEY=$API_KEY" >> .env
fi
echo "==> Chave de API Headscale configurada no .env com sucesso!"

# 9. Subir a API FastAPI e o Caddy (Executa Alembic migrations no startup)
echo "==> Construindo e subindo Cloud Control API e Caddy Reverse Proxy..."
$DOCKER_CMD compose -f docker-compose.prod.yml up -d --build api caddy

# 10. Validação Automática de Saúde dos Endpoints via Caddy (HTTPS)
echo "==> Aguardando emissão dos certificados SSL e validando endpoints via Caddy..."
API_STATUS="000"
HEADSCALE_STATUS="000"

for i in {1..30}; do
    API_STATUS=$(curl -sS --max-time 5 --resolve "$DOMAIN:443:127.0.0.1" -o /dev/null -w "%{http_code}" "https://$DOMAIN/api/health" 2>/dev/null || echo "000")
    HEADSCALE_STATUS=$(curl -sS --max-time 5 --resolve "vpn.$DOMAIN:443:127.0.0.1" -o /dev/null -w "%{http_code}" "https://vpn.$DOMAIN/health" 2>/dev/null || echo "000")

    if [ "$API_STATUS" = "200" ] && [ "$HEADSCALE_STATUS" = "200" ]; then
        break
    fi
    sleep 2
done

if [ "$API_STATUS" != "200" ] || [ "$HEADSCALE_STATUS" != "200" ]; then
    echo "=========================================================="
    echo "  ERRO: Falha na validação de saúde dos serviços em produção!"
    echo "=========================================================="
    echo "• Healthcheck da API (https://$DOMAIN/api/health): HTTP $API_STATUS"
    echo "• Headscale VPN (https://vpn.$DOMAIN/health):      HTTP $HEADSCALE_STATUS"
    echo "=========================================================="
    echo "Status dos containers:"
    $DOCKER_CMD compose -f docker-compose.prod.yml ps
    echo "Dica: verifique os logs com: $DOCKER_CMD compose -f docker-compose.prod.yml logs --tail=50 api headscale caddy"
    exit 1
fi

echo "=========================================================="
echo "          Cloud de Produção Implantada com Sucesso!       "
echo "=========================================================="
echo "• Portal Web (Frontend): https://$DOMAIN"
echo "• API REST da Cloud:     https://$DOMAIN/api"
echo "• Healthcheck da API:    https://$DOMAIN/api/health (HTTP $API_STATUS)"
echo "• Headscale VPN Server:  https://vpn.$DOMAIN/health (HTTP $HEADSCALE_STATUS)"
echo "• STUN Relay (UDP):      $DOMAIN:3478"
echo "=========================================================="
echo "Status dos containers:"
$DOCKER_CMD compose -f docker-compose.prod.yml ps
echo "=========================================================="
echo "Próximos passos simples:"
echo "1. No Proxmox: execute o instalador /root/install-local.sh apontando para $DOMAIN"
echo "2. No Painel Web (https://$DOMAIN): crie seu usuário admin e gere o token de ambiente"
echo "3. No Cliente (cloud-client): insira o token e acesse seus containers!"
echo "=========================================================="
