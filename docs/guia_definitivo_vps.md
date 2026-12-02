# 🏆 Guia Definitivo: Infraestrutura e Deploy da VPS em Produção

Este documento é o guia oficial e completo para entender, implantar e manter o ecossistema da **Cloud Control** em uma VPS de produção. Ele é dividido em duas partes fundamentais:
1. **[Parte 1: Como Funciona a Infraestrutura da VPS](#parte-1-como-funciona-a-infraestrutura-da-vps)** (Arquitetura, Docker, Portas, Segurança e Fluxo de Rede).
2. **[Parte 2: Tutorial Prático Passo a Passo](#parte-2-tutorial-prático-passo-a-passo-do-zero-à-produção)** (Do provisionamento da máquina até a conexão ponta a ponta).

---

# PARTE 1: Como Funciona a Infraestrutura da VPS

A VPS atua como o **Painel de Controle Central (Control Plane)** e o **Servidor de Coordenação VPN** de toda a plataforma. Ela não armazena as máquinas virtuais nem os containers dos clientes — quem executa as cargas de trabalho é o seu servidor **Proxmox VE** (local ou em datacenter). A VPS é a ponte segura que gerencia identidades, permissões, sessões e conecta clientes aos seus containers sem expor portas vulneráveis à internet.

---

## 1.1 Diagrama Geral da Infraestrutura

```mermaid
flowchart TD
    subgraph Internet ["Rede Pública / Internet"]
        WebUser([Navegador / Usuário Web])
        AgentHost([Host Proxmox VE\nAgente Local])
        ClientApp([Notebook / Cliente Desktop\nApp Tailscale Userspace])
    end

    subgraph VPS ["VPS Linux (Ex: Debian 12 / Ubuntu 22.04)"]
        subgraph PortsIn ["Portas Expostas no Firewall Público"]
            P80["TCP 80\n(HTTP ACME)"]
            P443["TCP 443\n(HTTPS Oficial)"]
            P3478["UDP 3478\n(STUN VPN)"]
            P22["TCP 22\n(SSH Admin)"]
        end

        subgraph DockerBridge ["Rede Docker Privada Isolada (cloud_prod_net)"]
            Caddy["cloud_prod_caddy\n(Caddy 2 Alpine)\nProxy Reverso & SSL Let's Encrypt"]
            API["cloud_prod_api\n(FastAPI / Python 3.13)\nAPI REST & WebSocket"]
            Headscale["cloud_prod_headscale\n(Headscale v0.23+)\nControle VPN & DERP Relay"]
            DB[("cloud_prod_db\n(PostgreSQL 16 Alpine)\nBanco de Dados")]
        end

        subgraph Volumes ["Armazenamento Persistente (Volumes Docker)"]
            VolDB[("prod_pg_data\nDados do Banco")]
            VolHS[("prod_headscale_data\nChaves & DB Headscale")]
            VolCaddy[("prod_caddy_data\nCertificados SSL Let's Encrypt")]
            DirFront["/var/www/cloud-control-app\nArquivos Estáticos SPA"]
        end
    end

    %% Conexões de Entrada
    WebUser -->|HTTPS :443| P443
    AgentHost -->|WSS :443 /api/ws/agent| P443
    ClientApp -->|HTTPS :443 /api/client/connect| P443
    ClientApp <===>|WireGuard / STUN :3478 UDP| P3478

    %% Roteamento Interno
    P443 --> Caddy
    P80 --> Caddy
    P3478 --> Headscale

    %% Roteamento do Caddy por Domínio e Rota
    Caddy -->|douglaspaz.site /| DirFront
    Caddy -->|douglaspaz.site /api*| API
    Caddy -->|vpn.douglaspaz.site :443| Headscale

    %% Comunicação Interna da API
    API -->|TCP 5432| DB
    API -->|HTTP 8080 (REST Interno)| Headscale

    %% Persistência
    DB -.-> VolDB
    Headscale -.-> VolHS
    Caddy -.-> VolCaddy
    Caddy -.-> DirFront
```

---

## 1.2 O que Roda em Containers Docker?

Na VPS, **100% dos serviços de aplicação rodam isolados em containers**. Nada de instalar PostgreSQL ou Caddy nativos via `apt` no sistema operacional base. Isso garante que a VPS permaneça limpa, sem conflitos de dependências e com backup e restauração triviais.

A stack é orquestrada pelo [`docker-compose.prod.yml`](file:///home/douglas/Documents/project_tcc/cloud_control_api/docker-compose.prod.yml):

### 1. `cloud_prod_caddy` (Proxy Reverso e Gerenciador SSL)
* **Imagem:** `caddy:2-alpine`
* **Função:** É o único container que recebe tráfego web direto da internet (portas 80 e 443).
* **SSL Automático:** O Caddy cuida sozinho da obtenção e renovação contínua de certificados TLS válidos junto à **Let's Encrypt** e **ZeroSSL**, tanto para `douglaspaz.site` quanto para `vpn.douglaspaz.site`.
* **Roteamento Inteligente:**
  * Se o acesso for na raiz de `douglaspaz.site/`, ele entrega os arquivos compilados do Frontend SPA montados do disco (`/srv/app/dist`).
  * Se o caminho for `douglaspaz.site/api*`, ele repassa via HTTP interno para o container da API (`http://api:8000`).
  * Se o domínio for `vpn.douglaspaz.site`, ele repassa para o Headscale (`http://headscale:8080`).

### 2. `cloud_prod_api` (Backend FastAPI)
* **Imagem:** Compilada a partir do [`Dockerfile`](file:///home/douglas/Documents/project_tcc/cloud_control_api/Dockerfile) do repositório.
* **Função:** Concentra toda a inteligência do sistema:
  * Autenticação de usuários administradores via JWT.
  * Servidor WebSocket (`/api/ws/agent`) mantendo canal bidirecional persistente com o Proxmox VE.
  * Validação de tokens de acesso gerados para clientes remotos.
  * Integração com a API do Headscale para criar usuários de rede e pré-autorizar nós (*pre-auth keys*).
  * **Auto-migração:** Ao iniciar, o entrypoint executa automaticamente `alembic upgrade head`, garantindo que o esquema do banco de dados esteja sempre sincronizado.

### 3. `cloud_prod_headscale` (Servidor de Coordenação VPN)
* **Imagem:** `headscale/headscale:latest`
* **Função:** Implementação em Go de código aberto do plano de controle do Tailscale.
* **Tarefas Principais:**
  * Atribui endereços IP privados virtuais (da faixa `100.64.0.0/10`) para os containers LXC e para os clientes remotos.
  * Distribui chaves públicas WireGuard entre os nós para que eles estabeleçam conexões seguras ponto a ponto (P2P).
  * Provê o relay DERP interno na porta HTTPS para conectar nós que estejam atrás de firewalls e NATs estritos.

### 4. `cloud_prod_db` (Banco de Dados Relacional)
* **Imagem:** `postgres:16-alpine`
* **Função:** Persiste os dados de toda a Cloud:
  * Usuários da Cloud e credenciais com hash seguro.
  * Ambientes registrados (cada Proxmox VE associado).
  * Containers publicados e seus respectivos status de sincronização.
  * Tokens de acesso de clientes e histórico de conexões.

---

## 1.3 Mapeamento de Portas e Segurança (O que fica Aberto e o que fica Fechado)

Para manter a VPS extremamente segura, aplicamos o **Princípio do Menor Privilégio de Rede**:

###  Portas Expostas Publicamente na VPS (Security Group / Firewall):

| Protocolo | Porta | Serviço | Motivo da Exposição |
| :---: | :---: | :---: | :--- |
| **TCP** | `22` | **SSH** | Administração remota do servidor Linux pelo terminal. |
| **TCP** | `80` | **HTTP (Caddy)** | Validação de domínio ACME HTTP-01 pela Let's Encrypt e redirecionamento obrigatório para HTTPS. |
| **TCP** | `443` | **HTTPS (Caddy)** | Canal unificado e criptografado para o Frontend, API REST, WebSocket do Proxmox e tráfego VPN do Headscale. |
| **UDP** | `3478` | **STUN (Headscale)** | **Crucial:** Protocolo STUN para perfuração de NAT (NAT Traversal). Sem essa porta UDP aberta, os clientes e containers não conseguem negociar conexão P2P direta. |

### 🔒 Portas Fechadas para a Internet (Acessíveis APENAS dentro da rede Docker):

| Porta | Serviço | Por que NÃO abrir para o mundo? |
| :---: | :---: | :--- |
| `5432` (TCP) | **PostgreSQL** | Nunca deve ser exposto à internet para evitar ataques de força bruta e injeção direta. Apenas a API fala com ele pelo hostname interno `db:5432`. |
| `8000` (TCP) | **FastAPI** | O backend não precisa ser público diretamente. O Caddy filtra o tráfego, aplica terminação SSL e faz o proxy seguro para `api:8000`. |
| `8080` (TCP) | **Headscale HTTP** | O Headscale internamente roda HTTP puro sem criptografia; o Caddy assume a ponta HTTPS em `vpn.douglaspaz.site` e repassa para `headscale:8080`. |

---

## 1.4 Estratégia de Domínios e Subdomínios

Adotamos a divisão em dois subdomínios para manter a separação de responsabilidades limpa e padronizada:

| Domínio / Subdomínio | Destino Interno | Para quem serve |
| :--- | :--- | :--- |
| **`douglaspaz.site`** | Frontend (`/srv/app/dist`) + API (`api:8000`) | Acessado por administradores no navegador, pelo Agente do Proxmox e pelos aplicativos de conexão de clientes. |
| **`vpn.douglaspaz.site`** | Headscale (`headscale:8080`) | Utilizado exclusivamente pelos daemons Tailscale (dentro dos containers LXC e no cliente desktop) como `login-server`. |

---

## 1.5 Onde Ficam Guardados os Dados? (Volumes Persistentes)

Se os containers forem destruídos ou recriados para atualização, **nenhum dado é perdido**, graças aos volumes Docker e diretórios mapeados no host:

1. **`prod_pg_data`** (Volume Docker): Guarda todas as tabelas, registros e bancos de dados do PostgreSQL em `/var/lib/postgresql/data`.
2. **`prod_headscale_data`** (Volume Docker): Guarda o banco SQLite interno e chaves privadas do Headscale em `/var/lib/headscale`.
3. **`prod_caddy_data`** (Volume Docker): Guarda as chaves privadas e certificados SSL emitidos pela Let's Encrypt em `/data`.
4. **`/var/www/cloud-control-app`** (Diretório no Host): Guarda os arquivos estáticos gerados pelo Vite (`index.html`, arquivos `.js` e `.css`).

---

# PARTE 2: Tutorial Prático Passo a Passo (Do Zero à Produção)

Siga este roteiro detalhado para subir uma VPS do absoluto zero em qualquer nuvem (Hostinger, DigitalOcean, Hetzner, AWS, Oracle Cloud, etc.).

---

## Passo 0: Configurar o DNS no seu Provedor de Domínio

Antes de tocar na VPS, acesse o painel onde você gerencia o seu domínio (ex: Cloudflare, Registro.br, etc.) e configure:

1. Adicione um **Registro A**:
   - **Nome:** `@` (ou o seu domínio raiz: `douglaspaz.site`)
   - **IP:** `IP_PUBLICO_DA_SUA_VPS`
   - **Proxy (se for Cloudflare):** **DNS Only (Nuvem Cinza)**
2. Adicione um segundo **Registro A**:
   - **Nome:** `vpn` (resultando em `vpn.douglaspaz.site`)
   - **IP:** `IP_PUBLICO_DA_SUA_VPS`
   - **Proxy (se for Cloudflare):** **DNS Only (Nuvem Cinza)**

> [!WARNING]
> No Cloudflare, **NUNCA** deixe a Nuvem Laranja ativada. O proxy do Cloudflare interfere no tráfego UDP STUN do Headscale e bloqueia conexões de longa duração.

---

## Passo 1: Liberar as Portas no Firewall da Nuvem (Security Group)

No painel web do seu provedor de VPS, localize a seção de **Firewall / Redes / Security Group** da instância e autorize as entradas:
- **TCP 22** (SSH)
- **TCP 80** (HTTP)
- **TCP 443** (HTTPS)
- **UDP 3478** (STUN Headscale)

---

## Passo 2: Conectar na VPS via SSH

Abra o terminal do seu computador e acesse a máquina remota:
```bash
ssh debian@IP_PUBLICO_DA_VPS
```
*(Caso seu usuário seja `ubuntu` ou `root`, ajuste o comando adequadamente).*

---

## Passo 3: Escolher o Método de Instalação

Você pode escolher entre a **Instalação Automática (Recomendada - 2 Minutos)** ou a **Instalação Manual Passo a Passo**.

###  Opção A: Instalação Automática com Script Turnkey (Recomendado)

O script [`scripts/setup_vps_production.sh`](file:///home/douglas/Documents/project_tcc/cloud_control_api/scripts/setup_vps_production.sh) instala o Docker, configura as senhas, gera a API Key e sobe todos os containers sem você precisar editar nada na mão.

Basta rodar no terminal da VPS:

```bash
# 1. Clonar o projeto
git clone https://github.com/Douglasgls/cloud_control_api.git
cd cloud_control_api

# 2. Executar o instalador passando seu domínio
chmod +x scripts/setup_vps_production.sh
./scripts/setup_vps_production.sh douglaspaz.site
```

Aguarde cerca de 90 segundos. Ao final, o script imprimirá o sumário com todos os containers saudáveis e os certificados SSL emitidos!

---

### 🛠️ Opção B: Instalação Manual Passo a Passo (Para Fins Didáticos)

Se você preferir executar cada comando individualmente para entender o que está acontecendo:

#### 3.1 Instalar o Docker e Docker Compose no Debian/Ubuntu:
```bash
sudo apt-get update && sudo apt-get install -y ca-certificates curl gnupg git openssl

sudo install -m 0755 -d /etc/apt/keyrings
curl -fsSL https://download.docker.com/linux/debian/gpg | sudo gpg --dearmor -o /etc/apt/keyrings/docker.gpg
sudo chmod a+r /etc/apt/keyrings/docker.gpg

echo \
  "deb [arch=$(dpkg --print-architecture) signed-by=/etc/apt/keyrings/docker.gpg] https://download.docker.com/linux/debian \
  $(. /etc/os-release && echo "$VERSION_CODENAME") stable" | \
  sudo tee /etc/apt/sources.list.d/docker.list > /dev/null

sudo apt-get update
sudo apt-get install -y docker-ce docker-ce-cli containerd.io docker-buildx-plugin docker-compose-plugin
sudo usermod -aG docker $USER
```
*(Faça logout e login novamente no SSH para recarregar o grupo docker).*

#### 3.2 Clonar o Projeto e Gerar o `.env`:
```bash
git clone https://github.com/Douglasgls/cloud_control_api.git
cd cloud_control_api

# Gerar senhas seguras
PG_PASS=$(openssl rand -hex 16)
JWT_SECRET=$(openssl rand -hex 32)

cat <<EOF > .env
ENVIRONMENT=production
DOMAIN=douglaspaz.site

POSTGRES_USER=admin
POSTGRES_PASSWORD=$PG_PASS
POSTGRES_DB=cloud_control_api

JWT_SECRET_KEY=$JWT_SECRET
JWT_ALGORITHM=HS256
JWT_ACCESS_TOKEN_EXPIRE_MINUTES=1440

FRONTEND_DIST_PATH=/var/www/cloud-control-app

HEADSCALE_URL=http://headscale:8080
HEADSCALE_PUBLIC_URL=https://vpn.douglaspaz.site
HEADSCALE_API_KEY=
HEADSCALE_TIMEOUT=10
EOF
```

#### 3.3 Atualizar o domínio no arquivo de configuração do Headscale:
```bash
sed -i "s|server_url: https://.*|server_url: https://vpn.douglaspaz.site|g" docker/headscale/config.prod.yaml
```

#### 3.4 Iniciar o Banco de Dados e o Headscale:
```bash
docker compose -f docker-compose.prod.yml up -d db headscale
```

#### 3.5 Gerar a Chave Administrativa da API Headscale:
Aguarde 5 segundos para o container subir e execute:
```bash
API_KEY=$(docker exec cloud_prod_headscale headscale apikeys create --expiration 365d | tail -n 1 | tr -d '\r')
sed -i "s|^HEADSCALE_API_KEY=.*|HEADSCALE_API_KEY=$API_KEY|g" .env
echo "Chave Headscale gerada e salva: $API_KEY"
```

#### 3.6 Preparar a pasta do Frontend:
```bash
sudo mkdir -p /var/www/cloud-control-app
# Copie os arquivos da build dist/ para /var/www/cloud-control-app/
```

#### 3.7 Subir a API FastAPI e o Caddy:
```bash
docker compose -f docker-compose.prod.yml up -d --build api caddy
```

---

## Passo 4: Validar os Endpoints Públicos

No terminal do seu computador (fora da VPS), teste se o SSL e os serviços estão respondendo:

```bash
# 1. Testar o Frontend
curl -sI https://douglaspaz.site | grep -i "HTTP/"
# Resposta esperada: HTTP/2 200

# 2. Testar o Healthcheck da API
curl -s https://douglaspaz.site/api/health
# Resposta esperada: {"status":"ok","message":"Deploy automático testado com sucesso!"}

# 3. Testar o Health do Headscale
curl -s https://vpn.douglaspaz.site/health
# Resposta esperada: {"status":"pass"}

# 4. Testar o Relay DERP
curl -sI https://vpn.douglaspaz.site/derp | grep -i "HTTP/"
# Resposta esperada: HTTP/2 426 Upgrade Required (Indica que o protocolo DERP está pronto)
```

---

## Passo 5: Conectar o Proxmox VE (Agente Local)

Com a VPS ativa, conecte o seu servidor Proxmox à Cloud:

1. **Ajuste de Relógio (Evitar SSL inválido no Proxmox):**
   No Proxmox, instale o `chrony` para evitar que restaurações de snapshot atrasem o relógio:
   ```bash
   apt-get install -y chrony
   systemctl restart chrony
   chronyc makestep
   ```
2. **Atualizar o instalador do Agent:**
   No arquivo `/root/install-local.sh` do Proxmox, configure:
   ```bash
   LOCAL_CLOUD_IP="douglaspaz.site"
   CLOUD_URL="https://douglaspaz.site/api"
   BACKEND_BRANCH="teste"
   FRONTEND_BRANCH="teste"
   ```
3. Execute o instalador no Proxmox:
   ```bash
   bash /root/install-local.sh
   ```
4. **Vincular na Cloud:**
   - Acesse `https://douglaspaz.site` pelo navegador e crie sua conta de administrador.
   - Crie um novo Ambiente (ex: `PVE-Casa`) e copie o **Environment Token**.
   - No painel local do Proxmox (`http://IP_LOCAL_PROXMOX:8000`), cole o token para registrar. O status mudará imediatamente para **Conectado**!

---

## Passo 6: Conectar Clientes e Usar Containers

1. No painel da Cloud (`https://douglaspaz.site`), publique um container LXC (ex: `teste`) e gere um **Token de Acesso de Cliente**.
2. No seu container LXC no Proxmox, ingresse na nova malha VPN:
   ```bash
   pct exec 100 -- tailscale up \
     --login-server=https://vpn.douglaspaz.site \
     --authkey=<PREAUTH_KEY> \
     --reset \
     --force-reauth \
     --hostname=teste
   ```
3. No aplicativo **`cloud-client`** do seu notebook:
   - Cole o token de acesso e clique em **Conectar**.
   - Adicione o serviço desejado (ex: Porta Remota `8080` ➔ Porta Local `8090`).
   - Acesse no seu navegador local: `http://localhost:8090`. O serviço interno do container abrirá de forma transparente e criptografada!

---

## Passo 7: Como Fazer Atualizações de Código (Sem Derrubar a VPS)

Sempre que você alterar o código do backend (`cloud_control_api`), basta rodar na VPS:

```bash
cd /home/debian/cloud_control_api
git pull origin main
docker compose -f docker-compose.prod.yml up -d --build api
docker image prune -f
```
Isso reconstrói apenas o container da API e reaplica migrações do banco instantaneamente, sem reiniciar o banco de dados nem interromper o Headscale ou os certificados do Caddy!
