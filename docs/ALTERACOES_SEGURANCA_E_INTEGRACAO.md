# Alterações de Segurança na Cloud Control API e Ações Necessárias nos Outros Repositórios

Este documento registra as melhorias de segurança implementadas na **`cloud_control_api`** e lista de forma objetiva o que precisa ser atualizado no **`proxmox-manager-api`** e no **`cloud-client`** para manter compatibilidade total e ativar todas as proteções ponta a ponta.

---

## 1. Resumo das Alterações na `cloud_control_api`

| Branch / Escopo | O que foi implementado | Impacto imediato |
| :--- | :--- | :--- |
| `feat/ws-authorization-bearer-header` | `WSS /api/ws/agent` agora aceita o JWT do agente no header HTTP `Authorization: Bearer <token>`. Mantém fallback temporário para `?token=` com `WARNING` de depreciação. | **Zero downtime** — agentes antigos continuam conectando até migrarem para o header. |
| `fix/require-auth-network-endpoints` | `GET /api/network/endpoints` passou a exigir autenticação (`401` sem credencial) e isolar escopo: JWT de usuário (ambientes do usuário), JWT de agente (ambiente do agente) ou `AccessToken` de cliente (`X-Access-Token` ou `Authorization: Bearer`, retornando **somente** o container autorizado). | **Breaking change** para o `cloud-client` se ele ainda chamar `/api/network/endpoints` sem header. |
| `feat/headscale-granular-acls` | Ativado `policy.mode: database` no Headscale (`config.prod.yaml` / `config.yaml`). Criado `HeadscalePolicyService` que gera política **default-deny** isolada por container (`tag:client-<id>` → `tag:ct-<id>:*`) via `PUT /api/v1/policy` e emite `PreAuthKeys` já marcadas com `aclTags`. | Isola tráfego lateral entre containers no mesmo ambiente (`env_<uuid>`): o cliente do FileGator acessa qualquer porta do FileGator (ex.: `8080`, `8979`), mas não alcança nenhum outro container (ex.: PostgreSQL) nem outros nós. |
| `fix/dns-name-collision-and-headscale-hostname` | Envia `tailscale_hostname` globalmente único (`<nome>-<ctid>-<short_env>`) no evento `container.provision`, limpa nós antigos em `RESET_AND_PROVISION` e mantém `<nome>.interno` amigável no catálogo. | Retrocompatível; elimina sufixos `-1`/`-2` quando o agente adota `tailscale_hostname`. |
| `feat/headscale-orphan-garbage-collector` | Cron periódico a cada 15 min no Worker ARQ (`cloud_prod_worker`) removendo usuários `env_*` órfãos, nós offline sem container/conexão após 10 min e registros fantasma no PostgreSQL. | Automático após deploy via CD. |
| `feat/revoke-active-sessions-on-token-revocation` | Revogar, excluir ou expirar um `AccessToken` agora encerra imediatamente sessões `PENDING`/`CONNECTED` (`status = REVOKED`), remove o nó do cliente no Headscale (cortando o túnel WireGuard) e agenda *delayed job* de revogação exata em `access_token.expires_at` + cron de segurança. | **Zero breaking changes** — funciona automaticamente via sync de tokens e Worker ARQ. |

---

## 2. Alterações Necessárias no `proxmox-manager-api`

### 2.1 Enviar JWT no Header do WebSocket (remover `?token=` da URL)
* **Onde:** cliente WebSocket que abre conexão com `/api/ws/agent`.
* **O que fazer:** trocar a URL de `wss://douglaspaz.site/api/ws/agent?token=<jwt>` para `wss://douglaspaz.site/api/ws/agent` enviando o header HTTP no handshake:
  ```python
  headers = {"Authorization": f"Bearer {agent_jwt}"}
  async with websockets.connect(ws_url, additional_headers=headers) as ws:
      ...
  ```
* **Benefício:** elimina a exposição do JWT do agente nos logs de acesso do Caddy e do Uvicorn.

### 2.2 Usar `tailscale_hostname` no provisionamento do LXC
* **Onde:** handler do evento WebSocket `container.provision`.
* **Payload enviado pela Cloud API:**
  ```json
  {
    "published_container_id": "...",
    "api_local_container_id": "...",
    "container_number": 100,
    "tailscale_hostname": "arquivos-100-55feda",
    "acl_tags": ["tag:ct-e6a119cacdee"],
    "preauth_key": "...",
    "headscale_url": "https://vpn.douglaspaz.site",
    "headscale_user": "env_55feda39-..."
  }
  ```
* **O que fazer:** usar `tailscale_hostname = payload.get("tailscale_hostname") or container.name` no `tailscale up`:
  ```bash
  tailscale up \
    --login-server="${headscale_url}" \
    --authkey="${preauth_key}" \
    --hostname="${tailscale_hostname}" \
    --reset
  ```
* **Importante:** continuar enviando o nome amigável (`"arquivos"`) no campo `name` do snapshot de `environment.sync`, para o catálogo continuar publicando `arquivos.interno`.
* **Sobre `acl_tags`:** o Headscale aplica automaticamente a tag `tag:ct-<id>` associada à `preauth_key`; o campo `acl_tags` no payload é informativo (não exige mudança obrigatória no `tailscale up`).

### 2.3 Fixar (pinar) a versão do Tailscale nos containers LXC
* **Onde:** serviço/script de instalação do Tailscale dentro do LXC e `.env` do agente.
* **O que fazer:** adicionar `TAILSCALE_VERSION=1.106.4` (mesma versão do `cloud-client`) e instalar via APT com *hold* para evitar quebras futuras de protocolo (como `ML-KEM-768` vs versões pré-1.106):
  ```bash
  apt-get update
  apt-get install -y --allow-downgrades "tailscale=${TAILSCALE_VERSION}"
  apt-mark hold tailscale
  ```

---

## 3. Alterações Necessárias no `cloud-client`

### 3.1 Enviar credencial em `GET /api/network/endpoints` (**Obrigatório**)
* **Motivo:** a rota `GET /api/network/endpoints` agora exige autenticação e retorna `401 Unauthorized` sem credencial.
* **O que fazer:** em todas as chamadas do `cloud-client` para `GET /api/network/endpoints`, incluir o `access_token` da sessão ativa no header **`X-Access-Token`** (ou `Authorization: Bearer <access_token>`):
  ```go
  req, err := http.NewRequestWithContext(ctx, http.MethodGet, baseURL+"/api/network/endpoints", nil)
  req.Header.Set("X-Access-Token", accessToken)
  ```
* **Resultado:** o cliente recebe exclusivamente o endpoint `.interno` e as portas do container ao qual aquele token dá acesso.

### 3.2 Alinhar versão embutida do Tailscale (`1.106.4+`)
* **Motivo:** versões anteriores a `1.106` (ex.: `1.98.9`, Cap `138`) não suportam o handshake híbrido pós-quântico `ML-KEM-768` (1.348 bytes) e entram em deadlock com containers LXC na `1.106.4` quando o Headscale anuncia `Cap: 152`.
* **O que fazer:** atualizar os binários embutidos (`tailscale` / `tailscaled`) do `cloud-client` para a mesma versão pinada no `proxmox-manager-api` (`1.106.4+`).

### 3.3 Sobre ACLs por container no cliente
* Nenhuma mudança de comando é necessária no `tailscale up` do `cloud-client`: a `preauth_key` retornada em `POST /api/client/connect` já vem vinculada no Headscale à tag `tag:client-<short_id>`, liberando todas as portas do próprio container (`tag:ct-<short_id>:*`) e bloqueando acesso a qualquer outro container do ambiente.

---

## 4. Checklist Pós-Deploy na VPS (Produção)

1. Após o merge e deploy de `feat/headscale-granular-acls`, reiniciar o container do Headscale para carregar `policy.mode: database`:
   ```bash
   cd ~/cloud_control_api
   docker compose -f docker-compose.prod.yml restart headscale
   ```
2. Verificar a política ACL aplicada no Headscale:
   ```bash
   docker exec cloud_prod_headscale headscale policy get
   ```
3. Reprovisionar/reconectar um container e um cliente e validar que:
   * O acesso a qualquer porta do próprio container autorizado (ex.: `8080` ou proxy adicional em `8979`) funciona normalmente via P2P.
   * O acesso a qualquer outro container no mesmo ambiente (ex.: PostgreSQL `100.64.0.x:5432`) é bloqueado pela ACL do Headscale.

