# Guia Completo de Execução e Reprodução Ponta a Ponta: Cloud Control, Proxmox e Cloud Client

Este documento descreve detalhadamente a arquitetura, o passo a passo de configuração e as lições aprendidas para configurar e reproduzir do zero o ecossistema completo da **Cloud Control**:
1. **Cloud Local (PC Principal)**: Docker com Caddy (HTTPS), FastAPI Backend, PostgreSQL, Headscale (VPN WireGuard/DERP) e Frontend SPA.
2. **Proxmox VE (Servidor Remoto)**: Agente de automação (`proxmox-manager-api`) e Container LXC publicado na malha (`100.64.0.1`).
3. **Cloud Client (Notebook do Usuário)**: Aplicação CLI/Wails que autentica por token, ingressa na malha e abre túneis locais para serviços (ex: FileGator, SSH).

---

## 1. Arquitetura e Fluxo de Comunicação

```mermaid
flowchart TD
    subgraph Client["Notebook Cliente (192.168.0.158)"]
        CLI["cloud-client (CLI / GUI)"]
        LocalPorts["Portas Locais\n(ex: 127.0.0.1:8091)"]
        Browser["Navegador (Firefox)\nhttp://teste.interno:8091"]
    end

    subgraph CloudPC["Cloud Local (192.168.0.181)"]
        Caddy["Caddy Reverse Proxy\n(:80, :443, :8443)"]
        API["Cloud Control API\n(:8000 interno)"]
        DB[(PostgreSQL 16\n:5432)]
        Headscale["Headscale VPN\n(:8080 interno, :3478 UDP)"]
        Frontend["Frontend SPA\n(LXC Connect)"]
    end

    subgraph Proxmox["Proxmox VE (192.168.0.175)"]
        Agent["Proxmox Agent\n(proxmox-manager-api)"]
        subgraph LXC["Container LXC 100 (teste)"]
            TS_LXC["Tailscale Node\n(100.64.0.1)"]
            FileGator["FileGator / Apache\n(:8080)"]
            SSH["OpenSSH\n(:22)"]
        end
    end

    %% Fluxo de Controle
    Browser -->|HTTP| LocalPorts
    LocalPorts -->|SOCKS5 / WireGuard| CLI
    CLI -->|1. HTTPS POST /api/client/connect| Caddy
    Caddy -->|/api*| API
    API -->|Consulta Banco| DB
    API -->|Cria PreAuthKey| Headscale
    Agent <-->|WebSocket Seguro| API

    %% Fluxo de Rede Mesh / DERP
    CLI -->|2. Ingressa na VPN :8443 e DERP :443| Caddy
    Caddy -->|/derp* e :8443| Headscale
    TS_LXC <-->|DERP Relay / WireGuard| Headscale
    CLI <===>|Túnel P2P Criptografado| TS_LXC
```

---

## 2. Passo 1: Subindo a Cloud Local (PC Principal)

### 2.1 Estrutura de Containers
A stack local é 100% orquestrada via Docker Compose:
- **`local_cloud_caddy`**: Ponto único de terminação TLS/HTTPS para o IP da máquina (`192.168.0.181`). Serve o Frontend na raiz `/`, repassa `/api*` para o backend, repassa `/derp*` na porta `443` para o Headscale e escuta na porta `8443` para a coordenação do Tailscale.
- **`local_cloud_api`**: Backend FastAPI com migrações automáticas do Alembic (`entrypoint.sh`).
- **`local_cloud_db`**: PostgreSQL 16 Alpine.
- **`local_cloud_headscale`**: Servidor de controle Tailscale/Headscale com DERP embutido.

### 2.2 Inicialização Automatizada
Na raiz do repositório `cloud_control_api`, execute:
```bash
./scripts/setup_local_cloud.sh
```

Esse script executa automaticamente:
1. Detecção do IP local ativo na interface de rede (ex: `192.168.0.181`).
2. Ajuste dinâmico do `Caddyfile` e `config.yaml` do Headscale com o IP correto.
3. Subida do PostgreSQL e Headscale via `docker-compose.local.yml`.
4. Geração de chave de API administrativa do Headscale (`headscale apikeys create`).
5. Subida da API FastAPI aplicando automaticamente todas as migrações (`alembic upgrade head`).
6. Subida do Caddy com certificados locais emitidos pela CA interna (`tls internal`).
7. Exportação do certificado raiz para `docker/certs/caddy-root.crt`.

### 2.3 Validação da Cloud
Teste os endpoints da Cloud:
```bash
# Healthcheck da API (HTTPS)
curl -k https://192.168.0.181/api/health

# Healthcheck do Headscale (HTTPS)
curl -k https://192.168.0.181:8443/health

# Handshake do DERP Relay (deve retornar HTTP 426)
curl -k -i https://192.168.0.181/derp
```

---

## 3. Passo 2: Integrando o Proxmox e o Container LXC

Para que o Proxmox e os containers confiem na autoridade certificadora local do Caddy, instale o certificado raiz emitido pela Cloud.

### 3.1 Instalar o Certificado Raiz no Proxmox e no LXC
No PC principal, envie o certificado raiz para o Proxmox:
```bash
scp docker/certs/caddy-root.crt root@192.168.0.175:/usr/local/share/ca-certificates/caddy-root.crt
```

Acesse o Proxmox e atualize as autoridades de certificação:
```bash
ssh root@192.168.0.175

# Atualiza no host do Proxmox
update-ca-certificates

# Copia e atualiza dentro do container LXC (ex: VMID 100)
pct push 100 /usr/local/share/ca-certificates/caddy-root.crt /usr/local/share/ca-certificates/caddy-root.crt
pct exec 100 -- update-ca-certificates
```

### 3.2 O Papel do Proxmox Agent (`proxmox-manager-api`)
1. O agente conecta à Cloud via WebSocket em `wss://192.168.0.181/api/ws/agent`.
2. Ao publicar um container no painel web, a Cloud envia a ordem de provisionamento com a `preauth_key` e o `headscale_url` (`https://192.168.0.181:8443`).
3. O agente executa dentro do container:
   ```bash
   pct exec 100 -- tailscale up --login-server https://192.168.0.181:8443 --authkey <PREAUTH_KEY> --hostname teste --reset
   ```
4. O container ganha um IP virtual da malha (ex: `100.64.0.1`) e passa a figurar como **ONLINE** na Cloud.

### 3.3 Sincronização Obrigatória de Relógio (NTP / Chrony) no Proxmox
> [!IMPORTANT]
> **Evitando o erro `certificate is not yet valid`:**  
> Servidores físicos Proxmox com bateria de placa-mãe (CMOS/RTC) fraca ou sem sincronização NTP imediata podem inicializar com horas ou dias de atraso. Se o Proxmox estiver no passado relativo à Cloud, a validação SSL rejeitará o WebSocket com o erro:  
> `WebSocket connection failed: [SSL: CERTIFICATE_VERIFY_FAILED] certificate is not yet valid (_ssl.c:1035)`.

Para blindar o Proxmox permanentemente:
1. **Instalar e configurar o Chrony com salto forçado (`makestep 1 -1`):**
   ```bash
   apt-get update && apt-get install -y chrony
   ```
   No `/etc/chrony/chrony.conf`, configure:
   ```ini
   pool a.st1.ntp.br iburst
   pool b.st1.ntp.br iburst
   pool 2.debian.pool.ntp.org iburst
   makestep 1 -1
   rtcsync
   ```
   > A diretiva `makestep 1 -1` instrui o sistema a forçar um salto imediato para a hora exata sempre que a diferença for maior que 1 segundo, sem esperar ajustes graduais.

2. **Garantir que o Agente só inicie após o relógio sincronizar:**
   Edite `/etc/systemd/system/agent-proxmox.service` e inclua `time-sync.target`:
   ```ini
   [Unit]
   Description=Proxmox Manager Agent (Local Cloud Test)
   After=network-online.target time-sync.target postgresql.service
   Wants=network-online.target time-sync.target
   ```
3. **Aplicar e reiniciar:**
   ```bash
   systemctl daemon-reload
   systemctl restart chrony
   systemctl restart agent-proxmox.service
   ```

---

## 4. Passo 3: Configurando e Conectando o Cliente (`cloud-cliente`)

No notebook de trabalho (cliente Linux), siga os passos abaixo:

### 4.1 Instalar o Certificado Raiz da Cloud
Para que o Go e o Tailscale validem o SSL sem flags inseguras:
```bash
sudo cp caddy-root.crt /usr/local/share/ca-certificates/caddy-root.crt
sudo update-ca-certificates
```

### 4.2 Desativar o Tailscaled do Sistema Operacional (Conflito de Porta)
O `cloud-client` possui seu próprio daemon embutido que roda em modo de rede de usuário (`--tun=userspace-networking`). Se o serviço do sistema estiver ativo, ele trava a porta e o socket:
```bash
sudo systemctl stop tailscaled
sudo systemctl disable tailscaled
```

### 4.3 Ajustar o Arquivo `.env` do Cliente
No diretório do projeto `cloud-cliente`:
```env
CLOUD_API_URL=https://192.168.0.181/api
```
> [!IMPORTANT]
> **Nunca inclua a porta `:8000`** na URL da Cloud! A porta 8000 é HTTP puro. Todo tráfego seguro deve passar pela porta padrão `443` gerenciada pelo Caddy.

### 4.4 Garantir Permissões de Usuário
O cliente grava estado em `~/.cloud-client/state/`. Certifique-se de que nenhum arquivo pertença ao `root`:
```bash
sudo chown -R $USER:$USER ~/.cloud-client
```

### 4.5 Executando a Conexão
Para conectar via terminal usando o token obtido no painel da Cloud:
```bash
./build/bin/cloud-client connect <SEU_TOKEN_DE_ACESSO> --debug
```

Fluxo executado pelo cliente:
1. Envia POST seguro para `https://192.168.0.181/api/client/connect`.
2. Recebe as credenciais (`login_server: https://192.168.0.181:8443`, `preauth_key`, `tailscale_ip: 100.64.0.1`).
3. Inicializa o `tailscaled` embutido com proxy SOCKS5 em `127.0.0.1:1055`.
4. Ingressa na malha Headscale e confirma a sessão na Cloud.
5. Inicia os proxies de encaminhamento de portas locais (`forwardings.json`).

---

## 5. Passo 4: Mapeamento de Portas e Acesso no Navegador

### 5.1 Como Funciona o Redirecionamento de Portas
O arquivo `~/.cloud-client/forwardings.json` define os mapeamentos de portas locais para portas do container de destino:

```json
{
  "teste": [
    {
      "id": "filegator",
      "name": "filegator",
      "remote_port": 8080,
      "local_port": 8091,
      "enabled": true
    }
  ]
}
```
* **Porta Remota (Container)**: `8080` (porta real onde o Apache/FileGator escuta dentro do LXC).
* **Porta Local (Cliente)**: `8091` (porta aberta na máquina do usuário em `127.0.0.1`).

### 5.2 Resolução de Nomes `.interno`
Para acessar usando o domínio amigável `teste.interno`:
Adicione ao `/etc/hosts` do cliente:
```text
127.0.0.1 teste.interno
```

### 5.3 Acesso no Navegador (Atenção ao Firefox!)
No navegador (Firefox ou Chrome), acesse:

👉 **`http://teste.interno:8091`**  
*(ou **`http://localhost:8091`**)*

> [!WARNING]
> **Obrigatório incluir `http://` no início!**  
> Se você digitar apenas `teste.interno:8091`, navegadores como o Firefox não reconhecem `.interno` como um domínio público de internet e interpretam o texto antes dos dois pontos como um protocolo de aplicativo (como `mailto:` ou `steam:`), exibindo o pop-up: *"Open the teste.interno link with System Handler?"*. Com `http://`, o navegador processa a requisição web imediatamente.

---

## 6. Gotchas e Problemas Conhecidos Solucionados

| Problema Encontrado | Causa Raiz | Solução Aplicada |
| :--- | :--- | :--- |
| `server gave HTTP response to HTTPS client` | A URL foi configurada com `:8000` (`https://...:8000`), mas a porta 8000 é HTTP puro do FastAPI. | Usar `https://192.168.0.181/api` (porta 443 do Caddy). |
| LXC Proxmox não conecta no Headscale | O backend enviava `headscale_url = http://headscale:8080` (resolvível apenas dentro da rede Docker). | Adicionado `effective_headscale_public_url` no backend para enviar `https://192.168.0.181:8443`. |
| Falha no DERP Relay (`<!DOCTYPE html> ... LXC Connect`) | O Tailscale tenta conectar em `https://.../derp` na porta 443, mas o Caddy servia a SPA do Frontend. | Adicionado `handle /derp* { reverse_proxy headscale:8080 }` no bloco da porta 443 do Caddy. |
| `dial unix .../tailscaled.sock: permission denied` | Arquivo `tailscaled.state` foi criado por execução anterior com `sudo`. | Executar `sudo chown -R $USER:$USER ~/.cloud-client` e rodar o cliente sem `sudo`. |
| Conflito de PID 1540 com Tailscale do sistema | O serviço `tailscaled.service` do systemd estava rodando na máquina cliente. | `sudo systemctl stop tailscaled && sudo systemctl disable tailscaled`. |
| Firefox pergunta se quer abrir com "System Handler" | Digitação sem protocolo (`teste.interno:8091`). O navegador interpreta como URI scheme. | Acessar explicitamente com **`http://`** (`http://teste.interno:8091`). |
| `certificate is not yet valid (_ssl.c:1035)` | Relógio do Proxmox atrasado em relação à Cloud (CMOS descarregada ou falta de NTP). O SSL rejeita o certificado emitido "no futuro". | Configurar `chrony` com `makestep 1 -1`, sincronizar via `ntp.br` e adicionar `time-sync.target` no serviço do agente. |

---

## 7. Comandos Rápidos de Diagnóstico

```bash
# 1. Verificar containers na Cloud
docker ps

# 2. Listar nós registrados no Headscale
docker exec local_cloud_headscale headscale nodes list

# 3. Testar comunicação SOCKS5 com o container a partir do cliente
curl -i -x socks5h://127.0.0.1:1055 http://100.64.0.1:8080/

# 4. Testar o encaminhamento de porta local no cliente
curl -i http://localhost:8091/

# 5. Visualizar logs do Headscale em tempo real
docker logs -f local_cloud_headscale

# 6. Visualizar logs do Caddy em tempo real
docker logs -f local_cloud_caddy
```
