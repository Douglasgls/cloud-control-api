# Roteiro Prático de Implantação e Transição na VPS (Produção)

Este roteiro orienta o processo de implantação da **Cloud Control API** em uma VPS de produção. Ele foi elaborado para responder às dúvidas estratégicas de transição, prevenir perda de dados e garantir uma instalação 100% limpa, segura e reproduzível.

---

## 1. 🧭 Decisão Estratégica: Qual Caminho Escolher?

Ao migrar uma infraestrutura antiga (serviços soltos no sistema) para a nova arquitetura (100% Dockerizada com Caddy, Headscale, Postgres e API), existem três caminhos possíveis:

| Cenário | Risco de Quebra | Custo | Complexidade | Recomendação |
| :--- | :--- | :--- | :--- | :--- |
| **Opção 1: Rodar os dois simultaneamente na mesma VPS** | 🔴 **Muito Alto** | R$ 0 | Muito Alta | ❌ **Não faça isso.** Haverá conflito imediato nas portas 80, 443 e 8443, além de choque no DNS e nos certificados SSL. |
| **Opção 2: Contratar uma 2ª VPS temporária** | 🟢 **Zero Risco** | R$ 10 a R$ 25 *(cobrança por hora/dias)* | Baixa | 🟡 **Excelente se você não quiser parar a VPS atual** ou tiver medo de perder configurações antigas. |
| **Opção 3: Limpeza Completa (ou Reset do SO) na VPS Atual** | 🟢 **Baixo** *(com backup)* | R$ 0 | Muito Baixa | 🟢 **A MELHOR ESCOLHA se a VPS atual for exclusiva para o TCC.** Máquina limpa, sem resíduos e com deploy em 1 comando. |

---

## 2. 🛡️ Fase 1: Backup Preventivo (Antes de Qualquer Mudança)

Antes de desligar ou formatar a VPS atual, salve o que for importante para a sua máquina local (seu PC).

Acesse a VPS via terminal no seu PC e execute:

```bash
# 1. Salvar os arquivos de configuração antigos (.env, chaves e certificados)
tar -czvf backup_vps_legada_$(date +%F).tar.gz /etc/headscale /etc/caddy ~/.env /var/www 2>/dev/null || true

# 2. Dump do banco de dados PostgreSQL (caso haja dados que você queira preservar)
docker exec $(docker ps -qf "name=postgres") pg_dump -U postgres cloud_control_api > backup_banco_$(date +%F).sql 2>/dev/null || true

# 3. Baixar os backups para o seu PC (execute no terminal do seu computador):
scp root@<IP_DA_VPS>:~/backup_*.tar.gz ~/Downloads/
scp root@<IP_DA_VPS>:~/backup_*.sql ~/Downloads/
```

---

## 3. 🧹 Fase 2: Preparando a VPS Atual para a Nova Stack

Se você escolheu a **Opção 3** (usar a VPS atual sem formatar o disco do zero), você precisa desativar os serviços legados para liberar as portas para os containers Docker.

### 3.1 Parar e Desativar Serviços Nativos do Systemd
Se você tinha Caddy, Headscale ou a API rodando como serviços diretos do Linux (systemctl):

```bash
# Parar os serviços
sudo systemctl stop caddy headscale cloud-control 2>/dev/null || true

# Desabilitar da inicialização
sudo systemctl disable caddy headscale cloud-control 2>/dev/null || true
```

### 3.2 Parar Containers Docker Antigos
```bash
# Para todos os containers antigos que possam estar rodando
docker stop $(docker ps -q) 2>/dev/null || true

# Remove containers antigos parados
docker rm $(docker ps -aq) 2>/dev/null || true

# Libera espaço em disco apagando imagens e redes não utilizadas
docker system prune -af
```

### 3.3 Garantir que as Portas Críticas estão 100% Livres
Verifique se nada está travando as portas da nova stack:
```bash
ss -tulpn | grep -E ":80 |:443 |:8443 |:5432 |:3478 "
```
*Se o comando não retornar nada, a sua VPS está pronta e limpa para receber os novos containers!*

---

## 4. 🌐 Fase 3: Validação do Domínio (DNS)

Certifique-se de que o seu domínio (ex: `douglaspaz.site`) esteja apontando diretamente para o IP da sua VPS:

1. No painel do seu registrador (Cloudflare, Hostinger, Registro.br, etc.):
   * **Tipo A:** `@` (ou nome do domínio) ➔ `IP_PUBLICO_DA_VPS`
   * **Tipo A:** `*` (wildcard, opcional) ➔ `IP_PUBLICO_DA_VPS`
2. **Atenção no Cloudflare:** O tráfego do Headscale e STUN (UDP 3478) precisa passar direto. Se usar Cloudflare, deixe a nuvem em modo **DNS Only** (Cinza), e não em modo Proxy (Laranja).

Teste se o apontamento já propagou:
```bash
ping -c 2 douglaspaz.site
```

---

## 5. 🚀 Fase 4: Instalação Automatizada da Nova Stack

Agora na VPS, execute o processo padronizado da nova arquitetura:

### 1. Clonar o Repositório
```bash
cd /opt
git clone https://github.com/SEU_USUARIO/cloud_control_api.git
cd cloud_control_api
git checkout main
```

### 2. Executar o Script de Setup em Comando Único
Execute o script de automação passando o seu domínio:

```bash
./scripts/setup_vps_production.sh douglaspaz.site
```

O script cuidará de tudo sozinho:
- Gera senhas aleatórias seguras para o PostgreSQL e JWT.
- Configura o `server_url` do Headscale e o `Caddyfile.prod` com seu domínio.
- Sobe o banco e o Headscale.
- Gera automaticamente a chave de API de 365 dias do Headscale e vincula no `.env`.
- Constrói o container da API rodando as migrações automáticas (`alembic upgrade head`).
- Sobe o Caddy, que solicita e instala o certificado SSL público da Let's Encrypt na hora.

---

## 6. 🧪 Fase 5: Validação da Nova Cloud em Produção

Após a conclusão do script, teste os endpoints a partir de qualquer computador:

```bash
# 1. Healthcheck da API (HTTPS público com SSL válido)
curl -i https://douglaspaz.site/api/health

# 2. Handshake do DERP Relay (deve retornar HTTP 426)
curl -i https://douglaspaz.site/derp

# 3. Headscale Server
curl -i https://douglaspaz.site:8443/health
```

Todos devem responder com códigos `200` ou `426` e sem nenhum erro de certificado SSL!

---

## 7. 🔌 Fase 6: Conectando o Proxmox e o Notebook Cliente

Como a VPS agora possui **certificados SSL públicos oficiais da Let's Encrypt**, a conexão de nós e clientes fica muito mais simples:

### 1. No Servidor Proxmox:
1. No arquivo de ambiente do agente Proxmox (`proxmox-manager-api`), configure:
   ```env
   CLOUD_API_URL=https://douglaspaz.site/api
   CLOUD_WS_URL=wss://douglaspaz.site/api/ws/agent
   ```
2. Reinicie o agente:
   ```bash
   systemctl restart proxmox-manager-api
   ```
3. Publique um container pelo painel web. O agente provisionará o container na malha pública sem pedir nenhum certificado `.crt`!

### 2. No Notebook Cliente (`cloud-cliente`):
1. No arquivo `.env` do cliente:
   ```env
   CLOUD_API_URL=https://douglaspaz.site/api
   ```
2. Conecte com o token gerado:
   ```bash
   ./build/bin/cloud-client connect <SEU_TOKEN_DE_PRODUCAO>
   ```
3. O cliente conectará ao Headscale, validará a rota DERP na porta 443 e abrirá os túneis locais (ex: `127.0.0.1:8091` para o FileGator).

> [!TIP]
> **Sincronização de Tempo no Proxmox:**  
> Certifique-se de que o host do Proxmox esteja com o serviço `chrony` ativo e com a diretiva `makestep 1 -1` no `/etc/chrony/chrony.conf` (conforme detalhado no Guia Local). Na VPS de produção, os hipervisores já mantêm o relógio atômico exato via hardware, mas o Proxmox local necessita de NTP para nunca rejeitar handshakes SSL por desvio de fuso.

---

## 8. 🔄 Fase 7: Manutenção e Atualizações Futuras

Sempre que você alterar o código da API e enviar novos commits para o repositório (`git push`):

Na VPS, basta rodar:
```bash
./scripts/deploy_vps.sh
```
O script fará o `git pull`, reconstruirá o container da API, aplicará eventuais novas migrações do Alembic e manterá o banco e o Headscale rodando sem interrupções.

