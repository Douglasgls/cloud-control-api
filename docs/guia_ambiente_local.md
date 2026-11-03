# Guia de Execução Local: Bancada Completa da Cloud Control

Este guia documenta como rodar o ecossistema completo da **Cloud Control** (Frontend SPA + API FastAPI + PostgreSQL + Headscale VPN + Caddy HTTPS) de forma 100% autônoma e descartável no seu computador, para testes de bancada com o Proxmox.

---

## 1. Arquitetura da Bancada Local

Todo o ecossistema roda através de containers Docker:

```
                  ┌─────────────────────────────────────┐
                  │          CLIENTES / BROWSER         │
                  └──────────────────┬──────────────────┘
                                     │
                 ┌───────────────────┴───────────────────┐
                 │ (Porta 443 HTTPS)     (Porta 8443)    │
                 ▼                                       ▼
    ┌─────────────────────────┐             ┌─────────────────────────┐
    │  Caddy (Frontend SPA &  │             │   Headscale (Controle   │
    │  Rotas /api da FastAPI) │             │      VPN Tailscale)     │
    └────────────┬────────────┘             └─────────────────────────┘
                 │
                 ▼ (Porta 8000 interna)
    ┌─────────────────────────┐
    │    Cloud Control API    │
    └────────────┬────────────┘
                 │
                 ▼ (Porta 5432 interna)
    ┌─────────────────────────┐
    │       PostgreSQL        │
    └─────────────────────────┘
```

| Componente | Endereço Local | Descrição |
| :--- | :--- | :--- |
| **Portal Web (Frontend)** | `https://<IP_LOCAL>/` | Interface SPA do `cloud-control-app` (login, criação de ambientes e visualização de tokens) |
| **Cloud Control API** | `https://<IP_LOCAL>/api` | API REST e WebSockets do FastAPI (com migrações automáticas do Alembic) |
| **Servidor Headscale** | `https://<IP_LOCAL>:8443` | Endpoint de coordenação e autenticação VPN do Tailscale |
| **PostgreSQL** | `localhost:5432` | Banco de dados relacional oficial |

---

## 2. Como Inicializar a Bancada Local

Basta executar um único comando na raiz do projeto:

```bash
./scripts/setup_local_cloud.sh
```

O script cuidará de:
1. Detectar o IP local da sua máquina na rede (ex: `192.168.0.181`).
2. Configurar os arquivos do Headscale e do Caddy dinamicamente.
3. Subir o PostgreSQL e o Headscale.
4. Gerar automaticamente a chave de API do Headscale e injetá-la na API FastAPI.
5. Subir a **Cloud Control API** executando as migrações do banco.
6. Subir o **Caddy**, emitindo certificados HTTPS válidos localmente e servindo o Frontend compilado.
7. Exportar o certificado raiz para `docker/certs/caddy-root.crt`.

---

## 3. Acessando a Interface Web (Frontend)

Abra o seu navegador (Firefox/Chrome) em:
```text
https://<SEU_IP_LOCAL>/
```
> Como o certificado é gerado pela autoridade local do Caddy (`tls internal`), aceite o aviso de segurança inicial do navegador. Você verá a tela da **Proxmox Cloud / Cloud Control App** pronta para login e criação de ambientes!

---

## 4. Conectando a VM do Proxmox

Para que a sua máquina virtual no Proxmox consiga se comunicar com a Cloud Local:

### 1. Enviar o certificado para a VM
```bash
scp docker/certs/caddy-root.crt root@<IP_DA_VM>:/usr/local/share/ca-certificates/
```

### 2. Confiar no certificado na VM
```bash
sudo update-ca-certificates
```

### 3. Conectar o Tailscale à Cloud Local
```bash
tailscale up --login-server https://<SEU_IP_LOCAL>:8443
```

---

## 5. Como Resetar o Ambiente

Se quiser desligar todos os containers e apagar os dados de teste:

```bash
docker compose -f docker-compose.local.yml down -v
```
