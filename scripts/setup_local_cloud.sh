#!/usr/bin/env bash
set -e

echo "=========================================================="
echo "    Inicializando Cloud Local para Testes com Proxmox     "
echo "=========================================================="

# 1. Detectar IP local principal
LOCAL_IP=$(hostname -I | awk '{print $1}')
if [ -z "$LOCAL_IP" ]; then
    LOCAL_IP="127.0.0.1"
fi
echo "==> IP Local detectado para a Cloud: $LOCAL_IP"

# 2. Atualizar o IP no config do Headscale e do Caddy
sed -i "s|server_url: https://.*|server_url: https://$LOCAL_IP:8443|g" docker/headscale/config.yaml
sed -i "s|default_sni .*|default_sni $LOCAL_IP|g" docker/caddy/Caddyfile
sed -i "s|^[0-9.]*, localhost {|${LOCAL_IP}, localhost {|g" docker/caddy/Caddyfile
sed -i "s|^[0-9.]*:8443, localhost:8443 {|${LOCAL_IP}:8443, localhost:8443 {|g" docker/caddy/Caddyfile

# 3. Subir containers de infraestrutura (Banco e Headscale)
echo "==> Subindo PostgreSQL e Headscale..."
docker compose -f docker-compose.local.yml up -d db headscale

echo "==> Aguardando Headscale ficar operacional..."
for i in {1..15}; do
    if docker exec local_cloud_headscale headscale version >/dev/null 2>&1; then
        echo "==> Headscale pronto!"
        break
    fi
    sleep 1
done

# 4. Criar usuário padrão no Headscale se necessário
docker exec local_cloud_headscale headscale users create default 2>/dev/null || true

# 5. Gerar API Key para a Cloud Control API
echo "==> Gerando chave de API no Headscale..."
API_KEY=$(docker exec local_cloud_headscale headscale apikeys create --expiration 90d | tail -n 1 | tr -d '\r')
echo "==> Chave gerada: $API_KEY"

# 6. Subir API e Caddy (com rebuild para garantir as migrações mais recentes)
echo "==> Construindo e subindo Cloud Control API e Caddy..."
HEADSCALE_API_KEY="$API_KEY" LOCAL_IP="$LOCAL_IP" docker compose -f docker-compose.local.yml up -d --build api caddy

echo "==> Aguardando Caddy emitir certificados e inicializar rotas..."
sleep 5

# 7. Exportar o certificado raiz do Caddy para teste em clientes/Proxmox
mkdir -p docker/certs
docker cp local_cloud_caddy:/data/caddy/pki/authorities/local/root.crt docker/certs/caddy-root.crt 2>/dev/null || true

echo "=========================================================="
echo "           Ambiente Cloud Local 100% Ativo!               "
echo "=========================================================="
echo "• Portal Web (Frontend): https://$LOCAL_IP"
echo "• API REST / WebSockets: https://$LOCAL_IP/api"
echo "• Healthcheck da API:    https://$LOCAL_IP/api/health"
echo "• Servidor Headscale:    https://$LOCAL_IP:8443"
echo "• Certificado Raiz CA:   docker/certs/caddy-root.crt"
echo ""
echo "----------------------------------------------------------"
echo "Passo a Passo para configurar na sua VM do Proxmox:"
echo "----------------------------------------------------------"
echo "1. Copie o certificado da sua máquina para a VM do Proxmox:"
echo "   scp docker/certs/caddy-root.crt root@<IP_PROXMOX_VM>:/usr/local/share/ca-certificates/"
echo ""
echo "2. Na VM do Proxmox, confie no certificado:"
echo "   sudo update-ca-certificates"
echo ""
echo "3. Conecte o tailscale/agent da VM à sua Cloud local:"
echo "   tailscale up --login-server https://$LOCAL_IP:8443"
echo "=========================================================="
