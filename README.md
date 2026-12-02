# Cloud Control API

Backend central da plataforma **Cloud Control**, responsável por orquestrar conectividade segura sob demanda entre clientes remotos, ambientes Proxmox VE (containers LXC/Docker) e uma malha VPN privada baseada em **Headscale (Tailscale/WireGuard)**.

A API concentra o **plano de controle** (autenticação, gestão de ambientes, autorização por tokens, sincronização em tempo real com agentes e provisionamento de nós no Headscale), enquanto o **plano de dados** opera preferencialmente em **P2P direto via WireGuard** entre cliente e ambiente de destino, utilizando o relay DERP apenas como canal de sinalização e fallback para redes restritivas.

---

## Visão Geral da Arquitetura

```text
                    +-------------------------------------------------------+
                    |               VPS — Plano de Controle                 |
                    |                                                       |
  Portal Web /      |  +-----------+    +-----------------+    +---------+  |
  Clientes /   HTTPS|  |  Caddy 2  |--->| Cloud Control   |--->|PostgreSQL  |
  Agentes      443  |  | (TLS/SSL) |    | API (FastAPI)   |    |   16    |  |
  ----------------->|  +-----+-----+    +--------+--------+    +---------+  |
                    |        |                   | API interna              |
                    |        | vpn.<domínio>     v                          |
                    |        +--------->+-----------------+                 |
                    |                   |    Headscale    |<-- 3478/UDP     |
                    |                   | (Coord. + DERP) |    (STUN)       |
                    +-------------------+-----------------+-----------------+
                                                 ^
                                                 | Sinalização / NAT traversal
               +---------------------------------+---------------------------------+
               |                                                                   |
               v                                                                   v
      +------------------+             WireGuard P2P direto               +------------------+
      |  Cliente Remoto  |<==============================================>|  Agente Proxmox  |
      |  (cloud-client)  |         (fallback via DERP se necessário)      |  (Containers)    |
      +------------------+                                                +------------------+
```

### Principais Responsabilidades
- **Gestão de Usuários e Ambientes:** cadastro e autenticação JWT de administradores, criação/listagem/exclusão de ambientes e isolamento lógico por ambiente.
- **Comunicação em Tempo Real com Agentes:** canal WebSocket (`/api/ws`) para registro de agentes Proxmox, heartbeats, sincronização de nós/containers publicados e despacho de comandos de provisionamento.
- **Orquestração VPN com Headscale:** criação de usuários isolados por ambiente, emissão de *pre-auth keys*, sincronização periódica do estado real dos nós e catálogo de endpoints/portas de rede.
- **Autorização e Ciclo de Vida de Conexões:** validação de tokens de acesso, emissão de credenciais de conexão para clientes, confirmação de sessão, auditoria e expiração automática de conexões pendentes.
- **Rotinas em Background (Lifespan):**
  - Limpeza periódica de conexões pendentes expiradas (a cada 180s e no startup).
  - Sincronização contínua de estado entre o banco relacional e o Headscale (intervalo configurável via `HEADSCALE_SYNC_INTERVAL`).

---

## Stack Tecnológica

| Camada | Tecnologia |
| :--- | :--- |
| Linguagem & Gerenciador | Python 3.13+, [uv](https://github.com/astral-sh/uv) |
| Framework Web & Realtime | FastAPI, Uvicorn, WebSockets |
| Persistência & Migrações | PostgreSQL 16, SQLAlchemy 2.0, `psycopg2-binary`, Alembic |
| Autenticação & Segurança | PyJWT (HS256), bcrypt, Pydantic Settings |
| Coordenação VPN Mesh | Headscale (WireGuard + STUN/DERP) |
| Proxy Reverso & TLS | Caddy 2 (Let's Encrypt automático em produção) |
| Qualidade & CI | Pytest (78 testes), GitHub Actions |

---

## Estrutura do Repositório

```text
cloud_control_api/
├── app/
│   ├── api/                 # Rotas voltadas ao cliente final e catálogo de rede
│   ├── auth/                # JWT, hash de senhas (bcrypt) e dependências de autenticação
│   ├── controllers/         # Rotas REST de autenticação, agentes e ambientes
│   ├── core/                # Configurações tipadas (Pydantic Settings)
│   ├── db/                  # Engine SQLAlchemy, SessionLocal e inicialização de schema
│   ├── dtos/                # Contratos de entrada/saída (Pydantic)
│   ├── integrations/
│   │   └── headscale/       # Cliente HTTP, mappers, DTOs e exceções do Headscale
│   ├── models/              # Modelos ORM (User, Environment, Connection, HeadscaleNode, etc.)
│   ├── realtime/            # Servidor WebSocket, gerenciador de conexões, protocolo e handlers
│   ├── repositories/        # Camada de acesso a dados por entidade
│   ├── services/            # Regras de negócio, sincronização e orquestração Headscale
│   ├── utils/               # Utilitários compartilhados (ex.: Circuit Breaker)
│   └── main.py              # Entrypoint FastAPI, rotas base e tarefas em background
├── alembic/                 # Histórico de migrações de banco de dados
├── docs/                    # Documentação arquitetural, protocolos e guias de deploy
├── tests/                   # Suíte de testes unitários e de integração (Pytest)
├── .github/workflows/       # Pipelines de CI (testes) e CD (deploy)
├── alembic.ini              # Configuração do Alembic
└── pyproject.toml           # Dependências e configuração do projeto/pytest
```

---

## Superfície da API

Todas as rotas da aplicação são expostas sob o prefixo `/api` (com documentação interativa disponível em `/docs` e `/redoc`).

| Grupo | Prefixo | Finalidade |
| :--- | :--- | :--- |
| **Health** | `/health`, `/api/health` | Verificação de disponibilidade da API |
| **Authentication** | `/api/auth` | Registro de usuários e login com emissão de token JWT |
| **Environments** | `/api/environments` | Criação, listagem e exclusão de ambientes gerenciados |
| **Agent** | `/api/agent` | Registro e desregistro de agentes Proxmox vinculados a um ambiente |
| **Realtime (WS)** | `/api/ws` | Canal WebSocket bidirecional para heartbeats, sincronização e eventos |
| **Client** | `/api/client` | Solicitação e confirmação de conexão de clientes remotos via token de acesso |
| **Network Discovery** | `/api/network` | Consulta ao catálogo de endpoints, DNS e portas publicadas |

---

## Variáveis de Ambiente

Crie um arquivo `.env` na raiz do projeto (ou injete via ambiente/Compose):

| Variável | Obrigatória | Padrão | Descrição |
| :--- | :---: | :--- | :--- |
| `DATABASE_URL` | Sim | — | String de conexão SQLAlchemy (ex.: `postgresql://user:pass@localhost:5432/cloud_control_api` ou `sqlite:///./dev.db`) |
| `JWT_SECRET_KEY` | Sim | — | Chave secreta usada para assinar tokens JWT (use um segredo forte gerado aleatoriamente em produção) |
| `JWT_ALGORITHM` | Não | `HS256` | Algoritmo de assinatura JWT |
| `JWT_ACCESS_TOKEN_EXPIRE_MINUTES` | Não | `1440` | Tempo de expiração dos tokens JWT em minutos |
| `HEADSCALE_URL` | Não | `""` | URL interna da API do Headscale (ex.: `http://headscale:8080`) |
| `HEADSCALE_PUBLIC_URL` | Não | `""` | URL pública do servidor de coordenação usada pelos clientes (ex.: `https://vpn.seu-dominio.com`) |
| `HEADSCALE_API_KEY` | Não | `""` | Chave administrativa para comunicação com o Headscale |
| `HEADSCALE_TIMEOUT` | Não | `10` | Timeout (em segundos) das requisições HTTP ao Headscale |
| `HEADSCALE_SYNC_INTERVAL` | Não | `30` | Intervalo (em segundos) da rotina periódica de sincronização com o Headscale |

---

## Como Executar

### Pré-requisitos
- Python 3.13+
- [uv](https://docs.astral.sh/uv/getting-started/installation/)
- PostgreSQL 16 (ou SQLite para desenvolvimento/testes locais)

### 1. Desenvolvimento Local

```bash
# Instalar dependências (incluindo grupo dev)
uv sync --frozen --group dev

# Aplicar migrações do banco de dados
uv run alembic upgrade head

# Iniciar o servidor em modo desenvolvimento
uv run uvicorn app.main:app --host 0.0.0.0 --port 8000 --reload
```

Após iniciar, a documentação interativa estará acessível em:
- Swagger UI: `http://localhost:8000/docs`
- ReDoc: `http://localhost:8000/redoc`

### 2. Produção (VPS com Docker, Caddy e Headscale)

Em produção, a stack recomendada roda isolada em rede Docker interna com **Caddy** na borda (terminação TLS via Let's Encrypt), **Headscale** com DERP embutido e **PostgreSQL 16**.

**Portas expostas no plano de controle da VPS:**
- `80/TCP` — redirecionamento HTTP para HTTPS e desafio ACME (Let's Encrypt)
- `443/TCP` — tráfego HTTPS da API/Portal (`https://<dominio>`) e do Headscale/DERP (`https://vpn.<dominio>`)
- `3478/UDP` — STUN para descoberta de NAT e negociação WireGuard P2P
- `22/TCP` — administração via SSH

As portas internas da API (`8000/TCP`), HTTP do Headscale (`8080/TCP`) e PostgreSQL (`5432/TCP`) permanecem inacessíveis externamente.

---

## Testes e Integração Contínua

A suíte cobre autenticação, expiração/sincronização de tokens, validação e segurança de conexões de clientes, integração e sincronização de estado com Headscale, exclusão de ambientes, catálogo de endpoints e circuit breaker.

```bash
# Executar toda a suíte de testes
uv run pytest -v
```

No GitHub Actions, o workflow [.github/workflows/tests.yml](.github/workflows/tests.yml) executa automaticamente `uv sync --frozen --group dev` e `uv run pytest -v` em todos os pushes e Pull Requests direcionados às branches `main` e `test`.

---

## Documentação Adicional

Documentos técnicos detalhados disponíveis no diretório `docs/`:
- [Arquitetura Atual](docs/CURRENT_ARCHITECTURE.md)
- [Fluxo Realtime](docs/REALTIME_FLOW.md)
- [Protocolo WebSocket](docs/WEBSOCKET_PROTOCOL.md)
- [Análise Técnica de Sincronização de Estado](docs/ANALISE_TECNICA_SINCRONIZACAO_ESTADO.md)
- [Guia de Integração com o Frontend](docs/GUIA_INTEGRACAO_FRONTEND.md)
