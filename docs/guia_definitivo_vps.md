# Guia Definitivo: Implantação da Cloud Control na VPS em Produção

Este guia é o documento oficial de referência para implantar o ecossistema completo da **Cloud Control** em uma VPS limpa (Debian 12/Ubuntu 22.04+). Ele consolida todas as etapas práticas, decisões de arquitetura, configurações de DNS/Firewall e lições aprendidas durante a transição do ambiente de bancada local para produção.

---

## 1. 🏗️ Visão Geral e Arquitetura do Sistema

A Cloud Control é uma plataforma de gestão centralizada de infraestrutura privada baseada em Proxmox VE, permitindo publicar containers LXC e acessá-los de forma segura e transparente por clientes remotos via VPN WireGuard em malha (Headscale / Tailscale).

```mermaid
flowchart TD
    User([Usuário / Navegador Web]) -->|TCP 443 HTTPS| Caddy[Caddy 2 Proxy Reverso\nLet's Encrypt SSL Oficial]
    Agent([Agent Proxmox VE\nRede Privada Local]) -->|WSS /api/ws/agent| Caddy
    Client([Cliente Desktop\nNotebook Remoto]) -->|HTTPS /api/client/connect| Caddy
    Client <===>|WireGuard P2P / DERP Relay\nUDP 3478 STUN| Headscale

    subgraph DockerStack ["Stack Docker de Produção (cloud_prod_net)"]
        Caddy -->|/ (Raiz)| FrontendSPA["Frontend SPA\n(React + Vite)"]
        Caddy -->|/api*| API["Cloud Control API\n(FastAPI / Uvicorn)"]
        Caddy -->|vpn.douglaspaz.site:443| Headscale["Headscale VPN\n(Controle & DERP Relay)"]
        API -->|PostgreSQL TCP 5432| DB[(PostgreSQL 16\nVolume prod_pg_data)]
        API -->|API REST Interna| Headscale
    end
```

### Componentes em Containers:

| Container | Imagem | Função |
| :--- | :--- | :--- |
| **`cloud_prod_caddy`** | `caddy:2-alpine` | Proxy reverso, terminação TLS com Let's Encrypt automático (portas 80 e 443), entrega do Frontend SPA e roteamento para a API e o Headscale. |
| **`cloud_prod_api`** | `cloud_control_api` | Backend FastAPI, autenticação JWT, WebSocket para agentes, orquestração de conexões e execução automática de migrações (`alembic upgrade head`). |
| **`cloud_prod_headscale`** | `headscale/headscale:latest` | Servidor de controle Tailscale/WireGuard auto-hospedado com servidor STUN (`UDP 3478`) e DERP relay integrados. |
| **`cloud_prod_db`** | `postgres:16-alpine` | Banco de dados relacional com volume Docker persistente (`prod_pg_data`). |

---

## 2. 🌐 Configuração de Domínio e DNS

Para produção com certificados SSL válidos e sem necessidade de importar CAs manuais, utilize um domínio próprio (exemplo: `douglaspaz.site`).

### 2.1 Registros DNS Necessários

No seu provedor de DNS (Cloudflare, Registro.br, Hostinger, Route53, etc.), crie **dois registros do tipo A** apontando para o IP público da VPS:

| Tipo | Nome / Host | Conteúdo / Destino | Proxy Status (Cloudflare) | Finalidade |
| :---: | :---: | :---: | :---: | :--- |
| **A** | `@` (ou `douglaspaz.site`) | `IP_PUBLICO_DA_VPS` | **DNS Only (Nuvem Cinza)** | Painel Web e API REST/WebSocket |
| **A** | `vpn` (ou `vpn.douglaspaz.site`) | `IP_PUBLICO_DA_VPS` | **DNS Only (Nuvem Cinza)** | Servidor de Controle Headscale e DERP |

> [!IMPORTANT]
> Se utilizar **Cloudflare**, desative obrigatoriamente a opção de Proxy (*Nuvem Laranja*) em ambos os registros. O proxy HTTP do Cloudflare bloqueia pacotes UDP STUN (porta 3478) e interfere no handshake WebSocket de longa duração e na validação ACME do Caddy.

---

## 3. 🛡️ Firewall e Regras de Segurança (Security Group)

No painel da sua VPS (ou no `ufw`), libere rigorosamente as seguintes portas:

| Protocolo | Porta | Direção | Finalidade |
| :---: | :---: | :---: | :--- |
| **TCP** | `22` | Entrada | Acesso administrativo via SSH |
| **TCP** | `80` | Entrada | Validação de domínio ACME HTTP-01 da Let's Encrypt e redirecionamento HTTPS |
| **TCP** | `443` | Entrada | Tráfego HTTPS oficial: Painel Frontend, API Backend e Headscale VPN |
| **UDP** | `3478` | Entrada | **STUN Headscale** (essencial para perfuração de NAT e conexão P2P direta entre cliente e container) |
| **TODOS** | * | Saída | Permitir downloads de pacotes, atualizações e comunicação externa |

> [!NOTE]
> Não é necessário abrir a porta `8000` (FastAPI), `5432` (PostgreSQL) nem `8080` (Headscale interno) para a internet. Essas portas comunicam-se exclusivamente dentro da rede interna Docker (`cloud_prod_net`), protegidas pelo Caddy.

---

## 4. ⚡ Instalação em Comando Único (Setup 100% Automatizado)

> [!TIP]
> **Você NÃO precisa criar nem editar o arquivo `.env` manualmente!**
> Criamos o script [`scripts/setup_vps_production.sh`](file:///home/douglas/Documents/project_tcc/cloud_control_api/scripts/setup_vps_production.sh) para fazer absolutamente **tudo do início ao fim**:
> 1. Detecta e instala Docker e Docker Compose automaticamente (se a VPS for virgem).
> 2. Configura as regras do firewall (UFW).
> 3. Gera senhas aleatórias seguras para o PostgreSQL e a chave JWT, criando o `.env` sozinho.
> 4. Inicia o banco de dados e o Headscale.
> 5. Gera a chave de API administrativa do Headscale e a injeta no `.env`.
> 6. Constrói a API FastAPI, executa as migrações do Alembic e sobe o Caddy com emissão de SSL oficial da Let's Encrypt.
> 7. Valida a saúde dos endpoints e exibe o status final.

### Como Executar em uma VPS Limpa:

Basta clonar o repositório e rodar o script passando o seu domínio:

```bash
# 1. Clonar o projeto
git clone https://github.com/Douglasgls/cloud_control_api.git
cd cloud_control_api

# 2. Executar o instalador automático
chmod +x scripts/setup_vps_production.sh
./scripts/setup_vps_production.sh douglaspaz.site
```

Em menos de **2 minutos**, sua VPS estará 100% operacional com todos os 4 containers ativos, certificados SSL válidos e pronta para receber o Agent do Proxmox e os Clientes!

---

## 5. 🛠️ O que Acontece por Baixo dos Panos (Referência Manual)

Para fins de estudo ou caso prefira executar cada etapa manualmente:

### 5.1 O Docker Compose Unificado (`docker-compose.prod.yml`)
Todos os serviços da Cloud rodam gerenciados por um único arquivo [`docker-compose.prod.yml`](file:///home/douglas/Documents/project_tcc/cloud_control_api/docker-compose.prod.yml):
- **`db`**: PostgreSQL 16 Alpine com volume persistente `prod_pg_data`.
- **`headscale`**: Servidor de VPN com porta UDP 3478 exposta.
- **`api`**: Backend FastAPI com migrações Alembic no startup.
- **`caddy`**: Proxy reverso com SSL Let's Encrypt nas portas 80 e 443.

### 5.2 Estrutura do Arquivo `.env` Gerado Automaticamente
O script gera o arquivo `.env` com a seguinte estrutura:

```bash
cat << 'EOF' > .env
# ==============================================================================
# Configurações de Produção - Cloud Control API
# ==============================================================================
ENVIRONMENT=production
DOMAIN=douglaspaz.site

# Banco de Dados PostgreSQL
POSTGRES_USER=admin
POSTGRES_PASSWORD=GereUmaSenhaSeguraAqui123!
POSTGRES_DB=cloud_control_api

# Segurança JWT
JWT_SECRET_KEY=93ebbb7845f7ca10a6afd23a361280148fc5ffe4b99c8b3489ace10ab8c685dc2d09643c702fa4c1ffa584286d2cc8557e72aacb89893570232906e475005a94
JWT_ALGORITHM=HS256
JWT_ACCESS_TOKEN_EXPIRE_MINUTES=1440

# Diretório dos arquivos estáticos compilados do Frontend
FRONTEND_DIST_PATH=/var/www/cloud-control-app

# Headscale
HEADSCALE_URL=http://headscale:8080
HEADSCALE_PUBLIC_URL=https://vpn.douglaspaz.site
HEADSCALE_API_KEY=
HEADSCALE_TIMEOUT=10
EOF
```

### 5.3 Preparação do Frontend Estático
Copie o build compilado da SPA para `/var/www/cloud-control-app`:
```bash
sudo mkdir -p /var/www/cloud-control-app
# Se estiver compilando localmente:
# rsync -avz ./dist/ debian@IP_DA_VPS:/var/www/cloud-control-app/
```

### 5.4 Inicialização dos Serviços Base
Inicie o banco de dados e o Headscale:
```bash
docker compose -f docker-compose.prod.yml up -d db headscale
```

### 5.5 Geração da Chave Administrativa da API Headscale
Gere uma API Key com validade de 365 dias para que a API consiga provisionar usuários e pre-auth keys:
```bash
HEADSCALE_KEY=$(docker exec cloud_prod_headscale headscale apikeys create --expiration 365d)
echo "API Key gerada: $HEADSCALE_KEY"

# Atualizar automaticamente no .env
sed -i "s/^HEADSCALE_API_KEY=.*/HEADSCALE_API_KEY=$HEADSCALE_KEY/" .env
```

### 5.6 Subida Completa da Stack e Migrações
Inicie todos os containers (incluindo o Caddy e a API):
```bash
docker compose -f docker-compose.prod.yml up -d --build
```

O container `cloud_prod_api` executará automaticamente as migrações do banco com o Alembic na inicialização:
```bash
docker logs --tail 30 cloud_prod_api
```

Verifique se todos os containers estão saudáveis:
```bash
docker compose -f docker-compose.prod.yml ps
```

---

## 6. 🌐 Verificação dos Certificados e Endpoints Públicos

Teste os endpoints diretamente pela internet para confirmar a emissão de SSL pela Let's Encrypt:

1. **Frontend**: `curl -sI https://douglaspaz.site` ➔ `HTTP/2 200`
2. **API Health**: `curl -s https://douglaspaz.site/api/health` ➔ `{"status":"ok",...}`
3. **Headscale Health**: `curl -s https://vpn.douglaspaz.site/health` ➔ `{"status":"pass"}`
4. **DERP Relay**: `curl -sI https://vpn.douglaspaz.site/derp` ➔ `HTTP/2 426 Upgrade Required` (Comportamento esperado do protocolo DERP)

---

## 7. 🖥️ Configuração do Servidor Proxmox VE (Agent)

No Proxmox físico ou virtualizado (`192.168.0.175`):

### 7.1 Prevenção de Clock Skew (Dessincronização de Relógio)
Em servidores Proxmox que sofrem suspensão, hibernação ou restauração de snapshot, o relógio do hardware pode atrasar, quebrando as validações TLS (`certificate is not yet valid`).

Instale e configure o `chrony` no host Proxmox:
```bash
apt-get install -y chrony
cat << 'EOF' > /etc/chrony/chrony.conf
pool a.st1.ntp.br iburst
pool b.st1.ntp.br iburst
pool pool.ntp.org iburst
makestep 1 -1
rtcsync
EOF
systemctl restart chrony
chronyc makestep
```

### 7.2 Instalação / Atualização do Agent via `install-local.sh`
O script `/root/install-local.sh` já suporta o apontamento para a nuvem pública e a seleção da branch `teste`:

1. No `/root/install-local.sh`, garanta os seguintes cabeçalhos:
   ```bash
   LOCAL_CLOUD_IP="douglaspaz.site"
   CLOUD_URL="https://douglaspaz.site/api"
   BACKEND_BRANCH="teste"
   FRONTEND_BRANCH="teste"
   ```
2. Execute o instalador:
   ```bash
   bash /root/install-local.sh
   ```
3. O script:
   - Clona o `proxmox-manager-api` (branch `teste`).
   - Compila o frontend do Proxmox Manager via Vite (branch `teste`).
   - Configura o serviço systemd com dependência de `time-sync.target`.

### 7.3 Vinculação do Agent com a Cloud
1. Abra a Cloud em `https://douglaspaz.site` e crie o usuário administrador.
2. Na aba **Ambientes**, crie um novo ambiente (ex: `PVE`) e copie o **Environment Token**.
3. No painel do Proxmox (`http://192.168.0.175:8000`), cole o token na caixa de diálogo de pareamento.
4. O Agent autenticará automaticamente contra `https://douglaspaz.site/api/agent/auth` e iniciará o WebSocket de controle.

---

## 8. 🐳 Publicação de Containers e Conexão de Clientes

### 8.1 Registro do Container na Malha VPN
Ao publicar um container LXC no Proxmox (ou ao re-autenticar após reinstalação da VPS), execute no container para registrá-lo na nova malha:

```bash
# Executado no Proxmox para o container 100:
pct exec 100 -- tailscale up \
  --login-server=https://vpn.douglaspaz.site \
  --authkey=<PREAUTH_KEY_DO_HEADSCALE> \
  --reset \
  --force-reauth \
  --hostname=teste
```

Verifique se o nó ingressou online no Headscale:
```bash
# Na VPS:
docker exec cloud_prod_headscale headscale nodes list
```
*(Ele aparecerá com um IP da rede `100.64.0.0/10`, exemplo: `100.64.0.2`)*.

### 8.2 Conexão via Aplicativo Cliente (`cloud-client`)
No notebook ou estação de trabalho do desenvolvedor:

1. Inicie o executável `cloud-client`.
2. Insira o token de conexão gerado para o container na Cloud.
3. Configure o **Serviço Personalizado** desejado:
   - Exemplo: Porta Remota `8080` (FileGator / Web) ➔ Porta Local `8090`.
4. Clique em **Conectar**.
5. Acesse no navegador local:
   ```text
   http://localhost:8090
   ```
O tráfego trafega ponta a ponta criptografado via WireGuard diretamente para o container LXC, sem expor portas à internet!

---

## 9. 🛠️ Solução de Problemas Comuns (Troubleshooting)

### Erro 1: `SSL: CERTIFICATE_VERIFY_FAILED: certificate is not yet valid`
- **Causa**: O relógio do Proxmox ou do Container está no passado em relação à emissão do certificado da Let's Encrypt.
- **Solução**:
  ```bash
  chronyc makestep
  date
  ```

### Erro 2: `Connection reset by peer` ou Tela em Branco ao Acessar Porta Local
- **Causa**: O container LXC ainda não ingressou no Headscale da nova VPS ou ingressou com outro IP, fazendo o cliente conectar no IP errado (ou em loopback local).
- **Solução**:
  1. Verifique `docker exec cloud_prod_headscale headscale nodes list` na VPS.
  2. Confirme se tanto o `client` quanto o container têm IPs distintos (ex: `100.64.0.1` e `100.64.0.2`).
  3. No app do cliente, clique em **Desconectar** e **Conectar** para recarregar o roteamento com o IP correto.

### Erro 3: `Agent Desconectado / JWT Expirado` após desvínculo
- **Causa**: O gerenciador de conexão interna do Agent foi interrompido pelo unlink.
- **Solução**: O método `notify_registration` do `proxmox-manager-api` agora religa o serviço automaticamente com `await self.start()`. Se necessário, basta reiniciar com `systemctl restart agent-proxmox.service`.

---

## 10. 🔄 Script Rápido de Atualização Contínua (Deploy de Código Novo)

Quando houver novas alterações no repositório `cloud_control_api`:

```bash
cd /home/debian/cloud_control_api
git pull origin main
docker compose -f docker-compose.prod.yml up -d --build api
docker image prune -f
```

---

Este guia garante uma instalação 100% autônoma, confiável, reproduzível e com padrões profissionais de segurança em qualquer provedor de VPS (DigitalOcean, Hetzner, AWS, Oracle Cloud, Hostinger, etc.).

