# Cloud Control API

O **Cloud Control API** é o backend central da plataforma de conectividade sob demanda para infraestruturas Proxmox VE e containers LXC/Docker. Ele atua como orquestrador entre os clientes de acesso remoto (`cloud-cliente`), os agentes locais do Proxmox (`proxmox-manager-api`) e a malha de rede segura gerenciada pelo **Headscale** (Tailscale/WireGuard).

---

##  Tecnologias

- **Linguagem & Runtime:** Python 3.13 com gerenciamento de dependências ultrarrápido via [uv](https://github.com/astral-sh/uv).
- **Framework Web:** [FastAPI](https://fastapi.tiangolo.com/) com rotas REST e WebSockets assíncronos.
- **Banco de Dados & ORM:** PostgreSQL 16 com [SQLAlchemy 2.0 (Async)](https://docs.sqlalchemy.org/) e migrações automáticas via [Alembic](https://alembic.sqlalchemy.org/).
- **Rede & VPN Mesh:** [Headscale](https://headscale.net/) integrado para coordenação WireGuard e relay DERP.
- **Proxy Reverso & SSL:** [Caddy](https://caddyserver.com/) com emissão automática de certificados TLS (Let's Encrypt em produção e CA interna local).
- **Containerização:** Docker e Docker Compose padronizados.

---

##  Estrutura do Repositório

```text
cloud_control_api/
├── app/
│   ├── core/           # Configurações globais (Settings/Pydantic) e segurança (JWT)
│   ├── db/             # Conexão assíncrona do SQLAlchemy e Base dos modelos
│   ├── models/         # Modelos de banco de dados (Ambientes, Tokens, Conexões)
│   ├── schemas/        # Schemas Pydantic / DTOs de entrada e saída
│   ├── routes/         # Rotas da API REST e WebSockets
│   └── services/       # Lógica de negócio (Headscale client, provisionamento, tokens)
├── migrations/         # Versões e migrações do banco (Alembic)
├── docker/
│   ├── caddy/          # Caddyfiles para ambiente local e produção
│   └── headscale/      # Configurações do Headscale (prefixos IP, portas e DERP)
├── docs/
│   ├── guia_definitivo_vps.md     # 🏆 Guia Definitivo: Do zero ao deploy na VPS com domínio real
│   ├── guia_ambiente_local.md     # Guia passo a passo para testes de bancada no PC
│   └── guia_deploy_vps_producao.md # Guia de arquitetura e implantação em VPS
├── scripts/
│   ├── setup_local_cloud.sh       # Inicialização automatizada da bancada local
│   ├── setup_vps_production.sh    # Deploy automatizado na VPS com comando único
│   └── deploy_vps.sh              # Script rápido de atualização contínua
├── Dockerfile          # Imagem Docker de produção da API (com Alembic no startup)
├── entrypoint.sh       # Executa 'alembic upgrade head' antes de iniciar o Uvicorn
├── pyproject.toml      # Configuração do projeto e dependências
└── docker-compose.*    # Arquivos compose para local e produção
```

---

## ⚡ Como Executar

### 1. Ambiente Local (Bancada de Testes no seu PC)
Para subir todo o ecossistema localmente (PostgreSQL, Headscale, Caddy e API) para testes com um Proxmox na mesma rede:

```bash
./scripts/setup_local_cloud.sh
```
> Consulte o [Guia de Execução Local](docs/guia_ambiente_local.md) para detalhes de configuração no Proxmox e no cliente.

### 2. Ambiente de Produção (VPS com Domínio Público e SSL)
Para subir na VPS com domínio real (ex: `douglaspaz.site`) e emissão automática de SSL Let's Encrypt:

```bash
./scripts/setup_vps_production.sh douglaspaz.site
```
> Consulte o [Guia Definitivo de Deploy na VPS](docs/guia_definitivo_vps.md) para o passo a passo completo, arquitetura, DNS, firewall e resolução de problemas.

### 3. Desenvolvimento Local (Direto na Máquina com uv)
Se preferir rodar a API fora do Docker:

```bash
# 1. Instalar dependências
uv sync

# 2. Configurar variáveis no .env
cp .env.example .env

# 3. Executar as migrações no banco
uv run alembic upgrade head

# 4. Iniciar o servidor de desenvolvimento
uv run uvicorn app.main:app --reload --port 8000
```

---

## 🔌 Principais Endpoints

| Método | Endpoint | Descrição |
| :--- | :--- | :--- |
| `GET` | `/api/health` | Healthcheck da API e status dos serviços |
| `POST` | `/api/client/connect` | Valida o token de acesso e entrega os parâmetros de conexão VPN |
| `POST` | `/api/client/confirm` | Confirma o estabelecimento bem-sucedido do túnel pelo cliente |
| `WS` | `/api/ws/agent` | Conexão WebSocket bidirecional para os agentes Proxmox |
| `GET` | `/docs` | Documentação interativa da API via Swagger UI |

---

## ⚙️ Variáveis de Ambiente (`.env`)

| Variável | Padrão | Descrição |
| :--- | :--- | :--- |
| `DATABASE_URL` | - | String de conexão assíncrona do PostgreSQL (`postgresql+asyncpg://...`) |
| `HEADSCALE_URL` | `http://headscale:8080` | URL interna para a API chamar o Headscale |
| `HEADSCALE_PUBLIC_URL` | `https://<IP_OU_DOMINIO>:8443` | URL pública que o Proxmox e clientes usam para autenticar na VPN |
| `HEADSCALE_API_KEY` | - | Chave de API administrativa gerada no Headscale |
| `JWT_SECRET_KEY` | - | Chave de assinatura para tokens JWT |
| `JWT_ACCESS_TOKEN_EXPIRE_MINUTES` | `1440` | Tempo de expiração dos tokens (em minutos) |
