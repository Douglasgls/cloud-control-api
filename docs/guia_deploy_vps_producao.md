# Guia Completo: Subindo a Cloud Control na VPS em Produção (Stack Docker com SSL Automático)

Este guia orienta como implantar o ecossistema completo da **Cloud Control** na sua **VPS de Produção** utilizando Docker Compose.

---

## 1. 🌟 Por que na VPS é Muito Mais Simples (Sem Certificados Manuais)?

No ambiente local de teste (bancada), como estávamos acessando a máquina diretamente pelo IP da rede local (`192.168.0.181`), o Caddy precisou emitir certificados locais (`tls internal`). Por isso foi necessário exportar o `caddy-root.crt` e rodar `update-ca-certificates` no Proxmox, no Container LXC e no Notebook.

### Na VPS com Domínio Real (ex: `douglaspaz.site`):
1. **Certificados Públicos Válidos e Gratuitos:** O Caddy se conecta automaticamente com a **Let's Encrypt** ou **ZeroSSL** e emite certificados SSL mundialmente reconhecidos.
2. **Zero Configuração de CA no Proxmox:** O Debian do Proxmox e os containers LXC já vêm de fábrica com a Let's Encrypt na lista de certificados confiáveis do sistema. **Não é necessário rodar nenhum comando de certificado!**
3. **Zero Configuração de CA no Notebook:** Qualquer cliente Linux, Windows ou Mac já confia automaticamente na URL `https://douglaspaz.site`.
4. **Tailscale Nativo sem Avisos:** O Tailscale conecta no Headscale sem nenhuma flag especial ou erro de handshake.

---

## 2. 🏗️ Arquitetura de Produção em Containers

Na VPS, **todos** os componentes rodam isolados em containers Docker:

```mermaid
flowchart TD
    Internet([Internet / Usuários / Proxmox / Clientes]) -->|Portas 80 e 443 HTTPS\nPorta 8443 (VPN)| Caddy[Caddy 2 Alpine\nSSL Automático Let's Encrypt]

    subgraph DockerNet["Rede Docker de Produção (cloud_prod_net)"]
        Caddy -->|/ (Frontend)| StaticFiles["Frontend SPA\n(LXC Connect)"]
        Caddy -->|/api*| API["Cloud Control API\n(FastAPI / Uvicorn)"]
        Caddy -->|/derp* e :8443| Headscale["Headscale VPN\n(:8080 e STUN :3478 UDP)"]
        API -->|SQL Assíncrono| Postgres[(PostgreSQL 16 Alpine\nVolume Persistente)]
        API -->|REST API Interna| Headscale
    end
```

| Container | Imagem | Papel em Produção |
| :--- | :--- | :--- |
| **`cloud_prod_caddy`** | `caddy:2-alpine` | Proxy reverso, SSL Let's Encrypt automático (portas 80 e 443), serve o Frontend em `douglaspaz.site` e o Headscale em `vpn.douglaspaz.site`. |
| **`cloud_prod_api`** | `cloud_control_api` | Backend FastAPI, executa migrações do banco (`alembic upgrade head`) na inicialização. |
| **`cloud_prod_headscale`** | `headscale/headscale:latest` | Servidor VPN WireGuard com STUN (`UDP 3478`) e relay DERP embutido. |
| **`cloud_prod_db`** | `postgres:16-alpine` | Banco de dados PostgreSQL com volume de dados dedicado (`prod_pg_data`). |

---

## 3. 🌐 Pré-requisitos na VPS

### 3.1 Apontamento de DNS (Obrigatório)
Antes de subir os containers, no painel do seu domínio (Cloudflare, Hostinger, Registro.br, etc.), aponte as entradas **A** para o IP público da sua VPS:
* `douglaspaz.site` ➔ `IP_PUBLICO_DA_VPS`
* `*.douglaspaz.site` (opcional, ou subdomínios) ➔ `IP_PUBLICO_DA_VPS`

> [!NOTE]
> Se usar **Cloudflare**, desative a nuvem laranja (Proxy) para o tráfego do Headscale/VPN ou configure como *DNS Only*, pois o Cloudflare gratuito não faz proxy de tráfego UDP (porta 3478) nem de portas não-padrão como 8443.

### 3.2 Portas Liberadas no Firewall da VPS
Certifique-se de que o firewall da VPS (Security Group da nuvem) permita:
```bash
sudo ufw allow 22/tcp    # Acesso SSH ao terminal
sudo ufw allow 80/tcp    # Validação ACME da Let's Encrypt e redirecionamento HTTP->HTTPS
sudo ufw allow 443/tcp   # HTTPS Oficial (Frontend, API e Headscale VPN)
sudo ufw allow 3478/udp  # Headscale STUN (perfuração de NAT do Tailscale - OBRIGATÓRIO)
```

---

## 4. 🚀 Passo a Passo de Instalação na VPS

### Passo 1: Clonar o Repositório na VPS
```bash
cd /opt  # ou o diretório de sua preferência
git clone https://github.com/SEU_USUARIO/cloud_control_api.git
cd cloud_control_api
```

### Passo 2: Configurar o Arquivo `.env` de Produção
Crie ou edite o `.env`:
```bash
cp .env.example .env
nano .env
```

Exemplo recomendado para o `.env` de produção:
```env
# Domínio público
DOMAIN=douglaspaz.site

# Banco de Dados
POSTGRES_USER=admin
POSTGRES_PASSWORD=GereUmaSenhaForteECriativaAqui!
POSTGRES_DB=cloud_control_api

# Segurança JWT
JWT_SECRET_KEY=GereUmaChaveAleatoriaDe64CaracteresAqui
JWT_ALGORITHM=HS256
JWT_ACCESS_TOKEN_EXPIRE_MINUTES=1440

# Caminho dos arquivos compilados do Frontend (npm run build do cloud-control-app)
FRONTEND_DIST_PATH=/var/www/cloud-control-app
```

### Passo 3: Iniciar o Banco e o Headscale
```bash
docker compose -f docker-compose.prod.yml up -d db headscale
```

### Passo 4: Gerar a Chave da API do Headscale
Gere a chave administrativa que o backend usará para provisionar nós:
```bash
HEADSCALE_KEY=$(docker exec cloud_prod_headscale headscale apikeys create --expiration 365d)
echo "HEADSCALE_API_KEY=$HEADSCALE_KEY" >> .env
```

### Passo 5: Iniciar Todos os Serviços
Suba a stack completa em segundo plano:
```bash
docker compose -f docker-compose.prod.yml up -d --build
```

O Caddy iniciará, falará com a Let's Encrypt e emitirá os certificados SSL válidos em questão de segundos!

---

## 5. 🔌 Como o Proxmox Conecta na VPS

Na VPS de produção, **não há necessidade de instalar certificados**:

1. No servidor Proxmox, configure a URL da Cloud no agente (`proxmox-manager-api`):
   ```env
   CLOUD_WS_URL=wss://douglaspaz.site/api/ws/agent
   CLOUD_API_URL=https://douglaspaz.site/api
   ```
2. Inicie o serviço do agente no Proxmox:
   ```bash
   systemctl restart proxmox-manager-api
   ```
3. Quando você for na interface da Cloud (`https://douglaspaz.site`) e publicar um container LXC:
   * A Cloud ordena o Proxmox a executar o comando de conexão.
   * O container LXC roda internamente:
     ```bash
     tailscale up --login-server https://vpn.douglaspaz.site --authkey <PREAUTH_KEY> --hostname teste
     ```
   * O LXC valida o certificado público da Let's Encrypt instantaneamente e entra na malha VPN (`100.64.0.1`) sem intervenção manual!

---

## 6. 💻 Como o Notebook Cliente (`cloud-cliente`) Conecta na VPS

No notebook do usuário, a configuração se resume a apontar para o domínio:

1. No arquivo `.env` do `cloud-cliente`:
   ```env
   CLOUD_API_URL=https://douglaspaz.site/api
   ```
2. Executar a conexão normalmente:
   ```bash
   ./build/bin/cloud-client connect <SEU_TOKEN_DE_ACESSO>
   ```
3. O cliente autentica na Cloud, recebe as instruções com `https://douglaspaz.site:8443`, conecta na malha e abre os túneis locais automaticamente (ex: `127.0.0.1:8091` -> FileGator no container LXC do Proxmox).

---

## 7. 🔄 Script Rápido de Atualização e Deploy na VPS

Para atualizar a Cloud Control API em produção quando houver novos commits:

```bash
#!/usr/bin/env bash
set -e

echo "==> Puxando atualizações do Git..."
git pull origin main

echo "==> Reconstruindo container da API e aplicando migrações..."
docker compose -f docker-compose.prod.yml up -d --build api

echo "==> Limpando imagens antigas..."
docker image prune -f

echo "==> Deploy concluído com sucesso!"
docker ps -f name=cloud_prod_api
```

---

## 8. 🛡️ Resumo Comparativo: Local vs. Produção

| Característica | Bancada Local (Seu PC) | Produção (VPS) |
| :--- | :--- | :--- |
| **Identificador** | Endereço IP (`192.168.0.181`) | Domínio Público (`douglaspaz.site`) |
| **Certificados SSL** | Autoassinados pelo Caddy (`tls internal`) | Oficiais e Globais (Let's Encrypt) |
| **Comando `update-ca-certificates`** | Obrigatório no Proxmox e no Cliente | **Desnecessário** (Zero comandos de certificado) |
| **Avisos no Navegador** | Alerta de "Potencial risco de segurança" | Cadeado verde/seguro instantâneo |
| **Conexão Proxmox** | Requer envio do arquivo `.crt` | Conecta direto via WSS e HTTPS |

---

## 9. ⚡ Automação Total: Script de Setup em Comando Único

Para que você não precise executar cada passo manualmente na VPS, criamos o script automatizado [`scripts/setup_vps_production.sh`](file:///home/douglas/Documents/project_tcc/cloud_control_api/scripts/setup_vps_production.sh).

### Como Usar na VPS:
Ao clonar o repositório em uma VPS limpa, execute um único comando passando o seu domínio:

```bash
./scripts/setup_vps_production.sh douglaspaz.site
```

### O que o script faz sozinho:
1. **Configuração de Segredos:** Gera senhas fortes aleatórias para o PostgreSQL (`openssl rand -hex 16`) e para o `JWT_SECRET_KEY`, gravando no `.env`.
2. **Atualização Dinâmica do Domínio:** Atualiza o domínio no `Caddyfile.prod` e no `config.prod.yaml` do Headscale.
3. **Frontend Placeholder:** Prepara o diretório `/var/www/cloud-control-app` com uma página inicial de status para que o Caddy não falhe na inicialização.
4. **Inicialização da Base:** Sobe o PostgreSQL e o Headscale em segundo plano.
5. **Geração Automática de API Key:** Aguarda o Headscale ficar pronto, cria o usuário `default` e gera uma chave de API válida por 365 dias, injetando-a automaticamente no `.env`.
6. **Deploy Completo da API e Caddy:** Constrói a imagem da API, roda as migrações do Alembic (`alembic upgrade head`) e inicia o Caddy, solicitando o certificado SSL público via Let's Encrypt.
7. **Exibe o Sumário Final:** Mostra a lista de containers ativos e as URLs finais de acesso.


