# Oracle ARM Catcher (GitHub Actions)

Este repositório cria automaticamente uma VM **Oracle Cloud Ampere A1**
(`VM.Standard.A1.Flex`, **2 OCPUs, 12 GB RAM, boot de 100 GB**, Ubuntu 24.04 ARM64) na região
**São Paulo (`sa-saopaulo-1`)**. Um workflow do GitHub Actions faz **uma tentativa a cada 30 minutos**
até a Oracle ter capacidade. Depois que a VM é confirmada, o workflow **se desliga sozinho**.

> O cron do próprio GitHub nunca disparou neste repositório. As tentativas a cada 30 min vêm de um
> **disparo externo** (cron-job.org chamando a API do GitHub), descrito na
> [seção 8.1](#81-disparo-externo-a-cada-30-min-cron-joborg).

> A VM fica **dentro do limite Always Free oficial**: 2 OCPUs e 12 GB de RAM (todo o A1 gratuito
> da tenancy) e boot de 100 GB (metade dos 200 GB gratuitos de armazenamento em bloco).
> Contas Pay As You Go reportadamente mantêm o antigo 4 OCPU / 24 GB sem cobrança, mas a Oracle
> não confirma. Para tentar isso, veja `A1_OCPU_LIMIT` na [seção 6](#6-lista-exata-dos-github-secrets).

O workflow só cria a VM. Ele não instala aplicações e não abre portas. Docker, PostgreSQL e os
serviços web ficam para depois, com você no controle (veja a [seção 14](#14-acesso-à-vm-via-ssh)).

---

## Sumário

1. [Visão geral da arquitetura](#1-visão-geral-da-arquitetura)
2. [Pré-requisitos Oracle Cloud](#2-pré-requisitos-oracle-cloud)
3. [Criar a API Key (usuário dedicado, menor privilégio)](#3-criar-a-api-key)
4. [Configurar VCN e subnet](#4-configurar-vcn-e-subnet)
5. [Obter os OCIDs](#5-obter-os-ocids)
6. [Lista exata dos GitHub Secrets](#6-lista-exata-dos-github-secrets)
7. [Configurar cada secret](#7-configurar-cada-secret)
8. [Executar manualmente](#8-executar-manualmente) e [disparo externo](#81-disparo-externo-a-cada-30-min-cron-joborg)
9. [Verificar os logs](#9-verificar-os-logs)
10. [Identificar sucesso e erros](#10-identificar-sucesso-e-erros)
11. [Desativar a automação](#11-desativar-a-automação)
12. [Limites e custos do GitHub Actions](#12-limites-e-custos-do-github-actions)
13. [Limites e riscos do Oracle Always Free](#13-limites-e-riscos-do-oracle-always-free)
14. [Acesso à VM via SSH](#14-acesso-à-vm-via-ssh)
15. [Testes e manutenção](#15-testes-e-manutenção)

---

## 1. Visão geral da arquitetura

```
cron-job.org (a cada 30 min) ── POST /dispatches ──┐
cron do GitHub (2,32 * * * *; não disparou aqui) ──┤
execução manual (Actions / gh workflow run) ───────┘
                                                   ▼
GitHub Actions
│
├─ job "catch"   (permissions: contents: read)
│   ├─ checkout + Python 3.13 (actions fixadas por SHA)
│   ├─ pip install --require-hashes  (SDK oficial `oci` com versão e hashes fixados)
│   └─ scripts/arm_catcher.py  (UMA tentativa, sem loop infinito)
│        1. valida configuração/secrets (sem imprimir nenhum)
│        2. confere se OCI_REGION é a home region da tenancy
│        3. procura a VM alvo (nome "oracle-docker-server" OU tag managed-by=oracle-arm-catcher)
│             RUNNING/STOPPED...   → "exists"        (não cria)
│             PROVISIONING/STARTING → "provisioning" (não cria)
│        4. proteção Always Free: A1 em uso + 2 OCPU/12 GB ≤ A1_OCPU_LIMIT/A1_MEMORY_LIMIT_GB (2/12),
│           volumes existentes + 100 GB ≤ 200 GB
│        5. valida subnet (pública) e imagem Ubuntu 24.04 aarch64 compatível com A1.Flex
│        6. LaunchInstance (1 chamada, sem retry automático, com opc-retry-token)
│        7. aguarda até 8 min pelo estado RUNNING
│
└─ job "disable-schedule"  (permissions: actions: write, issues: write; só roda se a VM existe/foi criada)
     ├─ gh workflow disable oracle-arm-catcher.yml
     └─ gh issue create  (menciona e atribui ao dono do repo → e-mail do GitHub)
```

### Por que não usar o binário `oci-arm-catcher` diretamente?

O projeto de referência ([deeplabua/oci-arm-catcher](https://github.com/deeplabua/oci-arm-catcher),
v0.1.11) foi avaliado lendo o README e o código-fonte. Ele é bom para rodar em loop numa máquina
local, mas não atende a vários requisitos deste cenário:

| Requisito | `oci-arm-catcher` | Este repositório |
|---|---|---|
| Uma tentativa por execução | Sim (`MAX_ATTEMPTS=1`) | Sim |
| Não duplicar VM entre execuções | **Não**: não consulta instâncias existentes; cada execução gera um novo `opc-retry-token` | Sim: consulta por nome/tag em todos os compartments visíveis |
| Distinguir "sem capacidade" de auth/cota pelo exit code | **Não**: ambos saem com código 1 (só o texto difere) | Sim (códigos e `result` distintos) |
| Confirmar estado RUNNING | **Não**: retorna logo após o `LaunchInstance` | Sim |
| Credenciais via GitHub Secrets | Só lê `~/.oci/config` + arquivo de chave em disco | Chave passada ao SDK **em memória** (`key_content`) |
| Instalação verificável | Script `curl \| sh` ou `cargo install` (compilação a cada execução) | `pip --require-hashes` |
| Proteção contra exceder Always Free | Não (depende do `LimitExceeded` da Oracle) | Sim (A1 e armazenamento) |

Por isso a solução usa um script próprio, pequeno e testado, com o
[SDK oficial da Oracle para Python](https://pypi.org/project/oci/) (`oci==2.191.0`). A lógica de
classificação de erros segue a do projeto de referência e a
[tabela de erros da API OCI](https://docs.oracle.com/en-us/iaas/Content/API/References/apierrors.htm).

### Arquivos

| Arquivo | Função |
|---|---|
| `.github/workflows/oracle-arm-catcher.yml` | Workflow (cron, manual, concorrência, permissões mínimas, auto-desativação) |
| `scripts/arm_catcher.py` | Lógica de provisionamento (uma tentativa, idempotente) |
| `tests/test_arm_catcher.py` | Testes (duplicatas, capacidade, erros, segredos nos logs, contrato com o SDK) |
| `requirements.in` / `requirements.lock` | Dependência de runtime e lock com hashes (usado no CI) |
| `requirements-dev.in` / `requirements-dev.lock` | Dependências de teste com hashes |
| `pytest.ini` | Configuração do pytest |

---

## 2. Pré-requisitos Oracle Cloud

1. **Conta Oracle Cloud** com **home region = Brazil East (São Paulo), `sa-saopaulo-1`**.
   Instâncias Always Free só podem ser criadas na home region, e ela não pode ser trocada depois.
   O script confere isso e falha com `config_error` se a região não for a home region.
2. **Nenhuma outra instância A1** ocupando a cota (o script se recusa a criar se a soma passar de
   `A1_OCPU_LIMIT` / `A1_MEMORY_LIMIT_GB`, hoje 2 / 12) e **no máximo 100 GB** já usados em
   boot/block volumes (100 + 100 = 200 GB).
3. **Uma VCN com subnet pública** ([seção 4](#4-configurar-vcn-e-subnet)).
4. **Um usuário de API com permissões mínimas** ([seção 3](#3-criar-a-api-key)).
5. **Um par de chaves SSH** para acessar a VM:
   ```bash
   ssh-keygen -t ed25519 -f ~/.ssh/oracle_docker_server -C oracle-docker-server
   ```
6. Recomendado: **Budget alert** (Billing & Cost Management → Budgets → Create budget, valor
   US$ 1, alerta em 100% do gasto real). Assim você fica sabendo de qualquer cobrança no mesmo dia.

> Nada neste repositório faz upgrade da conta para Pay As You Go nem habilita recursos pagos.

---

## 3. Criar a API Key

Recomendado: um **usuário dedicado** só para a automação, com uma política restrita. Assim, se a
chave vazar, o estrago fica limitado a criar ou gerenciar instâncias no compartment escolhido.

### 3.1 Grupo e usuário dedicados

No console da OCI (tenancies novas usam *Identity Domains*):

1. **Identity & Security → Domains → Default → User management → Groups → Create group**
   - Nome: `arm-catcher`
2. **Users → Create user**
   - Nome: `github-arm-catcher`, e-mail opcional. Deixe **sem** acesso ao console, se a opção existir.
   - Em *Groups*, adicione o usuário ao grupo `arm-catcher`.
3. **Identity & Security → Policies** (no compartment **raiz**) **→ Create policy**
   - Nome: `arm-catcher-policy`
   - Use o *manual editor* e cole (troque `<COMPARTMENT>` pelo nome do compartment onde a VM
     ficará, ou use a segunda versão se for usar a raiz/tenancy):

   ```
   Allow group 'Default'/'arm-catcher' to manage instance-family in compartment <COMPARTMENT>
   Allow group 'Default'/'arm-catcher' to use volume-family in compartment <COMPARTMENT>
   Allow group 'Default'/'arm-catcher' to use virtual-network-family in compartment <COMPARTMENT>
   Allow group 'Default'/'arm-catcher' to inspect compartments in tenancy
   Allow group 'Default'/'arm-catcher' to inspect instances in tenancy
   Allow group 'Default'/'arm-catcher' to inspect volume-family in tenancy
   ```

   Se a VM for criada **no compartment raiz** (mais simples em contas pessoais):

   ```
   Allow group 'Default'/'arm-catcher' to manage instance-family in tenancy
   Allow group 'Default'/'arm-catcher' to use volume-family in tenancy
   Allow group 'Default'/'arm-catcher' to use virtual-network-family in tenancy
   Allow group 'Default'/'arm-catcher' to inspect compartments in tenancy
   ```

   - As três primeiras linhas são a política oficial
     ["Let users launch compute instances"](https://docs.oracle.com/en-us/iaas/Content/Identity/Concepts/commonpolicies.htm)
     (sem `read app-catalog-listing`, que só é necessária para imagens do Marketplace).
   - As linhas `inspect ... in tenancy` permitem que a proteção contra duplicatas e o limite Always
     Free olhem **todos** os compartments, porque o limite vale para a tenancy inteira. Sem elas o
     script funciona, mas emite um aviso e só considera o compartment alvo.
   - Tenancies antigas, sem Identity Domains, usam `group arm-catcher` em vez de
     `group 'Default'/'arm-catcher'`.

> Alternativa mais simples (e **menos segura**): gerar a API key no seu próprio usuário
> administrador. Funciona, mas se a chave vazar, quem a tiver controla a tenancy inteira.

### 3.2 Gerar a API Key

1. Abra o usuário `github-arm-catcher` → **API keys** → **Add API key**.
2. Escolha **Generate API key pair** → **Download private key**, e depois **Add**.
   (Ou gere localmente e envie só a pública:)
   ```bash
   openssl genrsa -out ~/.oci/arm-catcher.pem 2048
   ```
   ```bash
   chmod 600 ~/.oci/arm-catcher.pem
   ```
   ```bash
   openssl rsa -pubout -in ~/.oci/arm-catcher.pem -out ~/.oci/arm-catcher_public.pem
   ```
   Depois, em **Add API key**, escolha **Paste a public key** e cole o conteúdo de
   `arm-catcher_public.pem`.
3. O console mostra uma **"Configuration file preview"** com `user`, `fingerprint`, `tenancy` e
   `region`. Esses são os valores dos secrets.
4. Guarde a chave privada fora deste repositório. O `.gitignore` já bloqueia `*.pem`, `*.key` e
   `.oci/` por precaução.

---

## 4. Configurar VCN e subnet

O script **não cria rede** (para não criar recursos sem a sua autorização). Faça uma vez no console:

1. **Networking → Virtual cloud networks → Actions → Start VCN Wizard →
   "Create VCN with Internet Connectivity"**, na região São Paulo e no compartment escolhido.
2. O assistente cria a VCN, uma **subnet pública**, uma subnet privada, um Internet Gateway, um
   NAT Gateway, um Service Gateway e as route tables. A tenancy Free Tier permite até 2 VCNs.
3. Use o OCID da **subnet pública** (`Public Subnet-...`) no secret `OCI_SUBNET_OCID`.
   O script recusa subnets privadas, porque a VM precisa de IP público para servir na internet.
4. **Security List da subnet pública** (VCN → Security → Security Lists → Default Security List):
   - Por padrão existe ingress TCP **22** de `0.0.0.0/0`. Se possível, restrinja ao **seu IP** (`x.x.x.x/32`).
   - **Não** abra a porta **5432 (PostgreSQL)**. Acesse o banco por túnel SSH ou pela rede Docker interna.
   - Abra 80/443 só quando for publicar os serviços web.

---

## 5. Obter os OCIDs

| Valor | Onde encontrar |
|---|---|
| **Tenancy OCID** | Menu do perfil (canto superior direito) → **Tenancy: \<nome\>** → *OCID* → Copy |
| **User OCID** | Identity → Domains → Default → Users → `github-arm-catcher` → *OCID* |
| **Fingerprint** | Mesmo usuário → **API keys** → coluna *Fingerprint* (`aa:bb:...`) |
| **Compartment OCID** | Identity → **Compartments** → compartment → *OCID*. Se usar a raiz, não precisa (o padrão é a tenancy) |
| **Subnet OCID** | Networking → Virtual cloud networks → sua VCN → **Subnets** → *Public Subnet* → *OCID* |
| **Image OCID** (opcional) | Só se quiser fixar a imagem: Compute → Images → *Canonical Ubuntu 24.04* **aarch64** → OCID |

Os OCIDs não são credenciais, mas ficam como secrets para não aparecerem nos logs (o GitHub mascara
valores de secrets).

---

## 6. Lista exata dos GitHub Secrets

| Secret | Obrigatório | Conteúdo |
|---|---|---|
| `OCI_USER_OCID` | **sim** | `ocid1.user.oc1..…` |
| `OCI_TENANCY_OCID` | **sim** | `ocid1.tenancy.oc1..…` |
| `OCI_FINGERPRINT` | **sim** | `aa:bb:cc:…` (16 pares) |
| `OCI_PRIVATE_KEY` | **sim** | Conteúdo **completo** do `.pem` privado da API key (com as linhas BEGIN/END) |
| `OCI_SUBNET_OCID` | **sim** | `ocid1.subnet.oc1.sa-saopaulo-1.…` (subnet **pública**) |
| `OCI_SSH_PUBLIC_KEY` | **sim** | Uma linha do arquivo **`.pub`** (ex.: `ssh-ed25519 AAAA… comentario`) |
| `OCI_COMPARTMENT_OCID` | não | Compartment da VM. Vazio = compartment raiz (tenancy) |
| `OCI_PRIVATE_KEY_PASSPHRASE` | não | Só se a chave privada da API tiver senha |
| `OCI_IMAGE_OCID` | não | Fixa uma imagem. Vazio = Ubuntu 24.04 aarch64 mais recente compatível com A1.Flex (validada pelo script) |

**Não são secrets** (estão no próprio workflow, em `env:`): `OCI_REGION=sa-saopaulo-1`,
`INSTANCE_DISPLAY_NAME=oracle-docker-server`, `INSTANCE_OCPUS=2`, `INSTANCE_MEMORY_GB=12`,
`INSTANCE_BOOT_VOLUME_GB=100`, `A1_OCPU_LIMIT=2`, `A1_MEMORY_LIMIT_GB=12`,
`IMAGE_OS=Canonical Ubuntu`, `IMAGE_OS_VERSION=24.04`, `ASSIGN_PUBLIC_IP=true`,
`RUNNING_WAIT_SECONDS=480`.

`A1_OCPU_LIMIT` e `A1_MEMORY_LIMIT_GB` definem quanto de A1 você assume como gratuito na sua conta.
O workflow usa o limite oficial, 2 / 12, que também é o padrão do script. O máximo aceito é 4 / 24,
o antigo Always Free: só aumente se a sua conta for Pay As You Go e você aceitar o risco de
cobrança. Nesse caso, aumente também `INSTANCE_OCPUS` / `INSTANCE_MEMORY_GB`. O script rejeita VM maior que esse limite, ou que somada às instâncias A1
existentes passe dele, e boot fora de 50–200 GB.

---

## 7. Configurar cada secret

**Pela interface:** repositório → **Settings → Secrets and variables → Actions → New repository
secret**. Use exatamente os nomes da tabela. Para `OCI_PRIVATE_KEY`, cole o arquivo `.pem`
inteiro, com quebras de linha.

**Pelo GitHub CLI** (rodando na raiz do repositório; os valores não ficam no histórico do shell
quando lidos de arquivo ou digitados no prompt):

```bash
gh secret set OCI_PRIVATE_KEY < ~/.oci/arm-catcher.pem
```
```bash
gh secret set OCI_SSH_PUBLIC_KEY < ~/.ssh/oracle_docker_server.pub
```
```bash
gh secret set OCI_USER_OCID
```
```bash
gh secret set OCI_TENANCY_OCID
```
```bash
gh secret set OCI_FINGERPRINT
```
```bash
gh secret set OCI_SUBNET_OCID
```
```bash
gh secret set OCI_COMPARTMENT_OCID
```

(Cada `gh secret set NOME` sem `<` pede o valor de forma interativa.)

Confira os nomes (os valores nunca são exibidos):

```bash
gh secret list
```

> **Ordem recomendada:** configure os secrets **antes** de enviar o workflow para a branch padrão.
> O agendamento começa a valer assim que o arquivo chega na `main`. Sem secrets, cada execução
> falharia com `config_error`.

---

## 8. Executar manualmente

O disparo manual tem o input **`dry_run`**, que vem **marcado por padrão**. Nesse modo o script
autentica, verifica home region, VM existente, cotas, subnet e imagem, **mas não cria nada**.
Comece sempre por ele.

**Interface:** **Actions → Oracle ARM Catcher → Run workflow →** deixe *"Somente validar"* marcado
→ **Run workflow**.

**CLI:**

```bash
gh workflow run oracle-arm-catcher.yml -f dry_run=true
```

Quando o dry run terminar com `Resultado: dry_run`, a automação está pronta. Execuções agendadas
**nunca** são dry run. Para forçar uma tentativa real agora:

```bash
gh workflow run oracle-arm-catcher.yml -f dry_run=false
```

### 8.1 Disparo externo a cada 30 min (cron-job.org)

**Por quê:** neste repositório o cron do GitHub (`schedule`) nunca disparou. Em 16/11/2026 passaram
quase 3 h sem nenhuma execução agendada, mesmo com o workflow ativo, cron válido, commits vinculados
à conta e depois de desabilitar e reabilitar o workflow. As execuções manuais sempre funcionaram.
A solução é chamar a mesma API usada no disparo manual (`workflow_dispatch`) a partir de um cron
externo. O agendamento do GitHub também pode atrasar ou descartar execuções em horários de pico
(veja a [seção 12](#12-limites-e-custos-do-github-actions)).

**1. Token restrito no GitHub**

- **GitHub → Settings → Developer settings → Personal access tokens → Fine-grained tokens →
  Generate new token**.
- **Repository access:** *Only select repositories* → este repositório.
- **Repository permissions → Actions: Read and write**. Todo o resto: *No access*.
- **Expiration:** defina um prazo (ex.: 90 dias) e renove se a caçada passar disso.

Com isso, o token só consegue disparar e gerenciar workflows deste repositório. Ele fica guardado
**apenas** no cron-job.org: não coloque esse token no repositório nem nos secrets.

**2. Job no [cron-job.org](https://cron-job.org)** (conta gratuita)

| Campo | Valor |
|---|---|
| URL | `https://api.github.com/repos/<DONO>/<REPOSITORIO>/actions/workflows/oracle-arm-catcher.yml/dispatches` |
| Schedule | A cada 30 minutos |
| Request method | `POST` |
| Header | `Authorization: Bearer <TOKEN>` |
| Header | `Accept: application/vnd.github+json` |
| Header | `X-GitHub-Api-Version: 2022-11-28` |
| Header | `Content-Type: application/json` |
| Request body | `{"ref":"main","inputs":{"dry_run":"false"}}` |

O `"dry_run":"false"` é **obrigatório**. Sem ele vale o padrão do disparo manual (`true`), que só
valida e nunca cria a VM.

**3. Teste**

Use *Test run* no cron-job.org. A resposta deve ser **HTTP 204** e a execução aparece logo depois:

```bash
gh run list --workflow=oracle-arm-catcher.yml --limit 3
```

Essas execuções aparecem com o evento **`workflow_dispatch`**, não `schedule`.

**Cuidados**

- **Não duplica a VM:** a `concurrency` do workflow e a checagem de VM existente valem para
  qualquer forma de disparo.
- **Consumo de minutos:** se o cron do GitHub começar a funcionar, as duas fontes vão disparar
  (~2.880 min/mês, acima da cota gratuita). Se aparecerem execuções `schedule` em
  `gh run list`, desligue o job do cron-job.org ou remova o bloco `schedule:` do workflow.
- **Depois do sucesso:** o workflow se desabilita sozinho, e as chamadas do cron-job.org passam a
  falhar sem efeito. Apague o job e revogue o token (veja a [seção 11](#11-desativar-a-automação)).

---

## 9. Verificar os logs

**Interface:** **Actions → Oracle ARM Catcher →** clique numa execução → job **"Tentar criar a
VM"** → passo **"Tentar provisionar (uma tentativa)"**. O resultado também aparece no *Summary*
da execução e como anotação (notice/warning/error).

**CLI:**

```bash
gh run list --workflow=oracle-arm-catcher.yml --limit 20
```
```bash
gh run view --log --job <JOB_ID>
```
```bash
gh run watch
```

Para ver só o resultado das últimas tentativas:

```bash
gh run list --workflow=oracle-arm-catcher.yml --limit 50 --json conclusion,createdAt,displayTitle
```

Na OCI, cada tentativa aceita aparece em **Compute → Instances** e em **Work requests**.

---

## 10. Identificar sucesso e erros

Cada execução escreve `Resultado: <valor>` no log e expõe `result` / `done` como outputs do job.

| `result` | Status no GitHub | Significado | O que acontece |
|---|---|---|---|
| `created` | ✅ | Oracle aceitou e a VM chegou a **RUNNING**. O log mostra o OCID | Agendamento **desabilitado** e **issue de aviso** aberta (e-mail) |
| `exists` | ✅ | A VM alvo já existe (RUNNING, STOPPED etc.) | Agendamento **desabilitado** e **issue de aviso** aberta. Nada é criado |
| `provisioning` | ✅ | A VM existe, mas ainda está PROVISIONING/STARTING (ou não chegou a RUNNING em 8 min) | Nada é criado. A próxima execução confirma |
| `no_capacity` | ✅ | `Out of host capacity`, o caso normal | Tenta de novo no próximo cron |
| `rate_limited` | ✅ (aviso) | HTTP 429 da OCI | Espera o próximo cron (backoff natural de 30 min) |
| `transient_error` | ✅ (aviso) | 5xx, `409 IncorrectState`, timeout/rede | Tenta de novo no próximo cron |
| `dry_run` | ✅ | Validação manual sem criação | Nada |
| `auth_error` | ❌ exit 10 | 401: usuário, fingerprint, chave ou região errados | Corrija os secrets |
| `quota_exceeded` | ❌ exit 11 | `LimitExceeded` / `QuotaExceeded` da OCI, **ou** a proteção Always Free do script | Libere a cota ou revise as instâncias/volumes existentes |
| `config_error` | ❌ exit 12 | Secrets ausentes/malformados, OCID inexistente (404), sem permissão IAM, subnet privada, região que não é a home | Corrija a configuração (a mensagem diz o quê) |
| `launch_failed` | ❌ exit 13 | A Oracle aceitou, mas a instância foi para TERMINATED | Veja o Work Request no console |

Os erros fatais (❌) **não** desativam o agendamento. O GitHub envia e-mail de falha (para quem
alterou o cron por último) e o workflow continua tentando até você corrigir ou desativar.

**Retry e rate limit:** o `LaunchInstance` é chamado **uma única vez** por execução, sem retry
automático. As leituras (listar instâncias, imagens etc.) usam retry curto com backoff
exponencial e jitter (no máximo 4 tentativas e 60 s), como a Oracle recomenda para 429/5xx.

**Proteções contra duplicatas:**

1. `concurrency` no workflow: nunca há duas execuções simultâneas, e a que está em andamento não
   é cancelada.
2. Antes de criar, o script procura uma instância não terminada com o nome `oracle-docker-server`
   **ou** com a tag `managed-by=oracle-arm-catcher` (aplicada na criação), em todos os
   compartments visíveis. Estados PROVISIONING/STARTING contam como "já existe".
3. `opc-retry-token` derivado do `run_id`: se a mesma requisição for reenviada, a OCI devolve a
   instância já criada em vez de criar outra.
4. Depois do sucesso, o workflow se desativa.

---

## 11. Desativar a automação

**Automático:** com `result=created` ou `exists`, o job `disable-schedule` (única parte do
workflow com `actions: write` e `issues: write`) roda `gh workflow disable` e abre uma issue
"✅ VM Oracle ARM pronta" com o OCID, o estado e o link da execução.

**Aviso por e-mail:** a issue menciona o dono do repositório e é atribuída a ele, e o GitHub
manda e-mail nos dois casos. Confira em **GitHub → Settings → Notifications** se o e-mail está
ligado para *Participating, @mentions and custom*; vem ligado por padrão. Falhas fatais
(`auth_error`, `quota_exceeded` etc.) já geram o e-mail padrão do GitHub de "workflow failed".
Execuções `no_capacity` terminam em verde e não geram e-mail.

**Manual (interface):** **Actions → Oracle ARM Catcher → menu "…" → Disable workflow**.

**Manual (CLI):**

```bash
gh workflow disable oracle-arm-catcher.yml
```

Para reativar (ex.: depois de excluir a VM e querer capturar outra):

```bash
gh workflow enable oracle-arm-catcher.yml
```

**Disparo externo:** desabilitar o workflow já faz as chamadas do cron-job.org falharem sem
efeito. Para limpar de vez, apague (ou pause) o job no cron-job.org e revogue o token em
**GitHub → Settings → Developer settings → Fine-grained tokens**
([seção 8.1](#81-disparo-externo-a-cada-30-min-cron-joborg)).

Para remover de vez, apague `.github/workflows/oracle-arm-catcher.yml` da branch padrão.
Se quiser, revogue também a API key do usuário `github-arm-catcher` no console da OCI.

---

## 12. Limites e custos do GitHub Actions

> ⚠️ **Leia antes de ativar, porque este é o principal risco de custo do projeto.**

- Em repositório **privado**, o uso de runners hospedados é cobrado. Pela
  [documentação de billing](https://docs.github.com/en/billing/concepts/product-billing/github-actions),
  o plano **Free** inclui **US$ 12/mês** e o **Pro**, **US$ 18/mês**. O Linux 2-core custa
  **US$ 0,006/min**, o que dá ≈ **2.000 min** (Free) ou ≈ **3.000 min** (Pro).
- O GitHub arredonda cada job para **minutos inteiros**. Este job leva ~30–60 s, então cada
  execução custa **≥ 1 minuto**.
- **Configuração atual, a cada 30 minutos:** 2 × 24 × 30 = **~1.440 execuções/mês ≈ 1.440 min**.
  Cabe nos ~2.000 min do plano Free, com folga para os minutos extras da execução que espera a VM
  chegar a RUNNING e para os dry runs manuais. Se o repositório tiver outros workflows, eles
  dividem a mesma cota.
- A cada 5 minutos seriam ~8.640 min/mês. No plano Free sem forma de pagamento, a cota acabaria em
  ~7 dias e as execuções seriam bloqueadas. Com pagamento, sairia ≈ US$ 40/mês de excedente.
- Outras frequências (troque o `cron` no workflow):

  | Frequência | `cron` | Minutos/mês | Cabe no Free (2.000)? |
  |---|---|---|---|
  | 5 min | `2-59/5 * * * *` | ~8.640 | Não |
  | 15 min | `2-59/15 * * * *` | ~2.880 | Não (cabe no Pro: 3.000) |
  | 20 min | `2-59/20 * * * *` | ~2.160 | Por pouco, não (cabe no Pro) |
  | **30 min (atual)** | `2,32 * * * *` | ~1.440 | **Sim** |

  Outra opção: tornar o repositório **público**. Runners padrão são gratuitos em repositórios
  públicos, e os secrets continuam protegidos, mas os logs (OCIDs da VM, horários) ficam visíveis.
  Repositórios públicos também têm o agendamento desativado após 60 dias sem atividade.
- O agendamento pode **atrasar ou ser descartado** em horários de pico. O início de cada hora é o
  pior momento, por isso o cron roda nos minutos 2 e 32 (`2,32`). Agendamentos rodam só na branch
  padrão. **Neste repositório o cron nunca disparou**, e o disparo vem do cron-job.org
  ([seção 8.1](#81-disparo-externo-a-cada-30-min-cron-joborg)). O consumo é o mesmo: ~1.440
  min/mês, contanto que só uma das duas fontes esteja ativa.
- Acompanhe o consumo em **Settings (da conta) → Billing → Usage** e configure alertas de 90%/100%.

---

## 13. Limites e riscos do Oracle Always Free

Segundo a [página oficial de recursos Always Free](https://docs.oracle.com/en-us/iaas/Content/FreeTier/freetier_topic-Always_Free_Resources.htm)
(consultada em 16/11/2026):

- **Ampere A1:** 1.500 OCPU-hora + 9.000 GB-hora por mês, equivalente a **2 OCPUs e 12 GB** no
  total da tenancy. O projeto de referência registra que esse limite caiu de 4 OCPU / 24 GB para
  2 / 12 em 15/06/2026, sem anúncio. Limites podem mudar de novo.
- **Armazenamento:** **200 GB** somando boot e block volumes, mais 5 backups de volume.
- **Home region obrigatória.** Volumes fora da home region são cobrados.
- **"Out of host capacity"** é esperado e pode durar horas, dias ou semanas. Não há garantia de
  que a VM será obtida.
- **Recuperação por ociosidade:** a Oracle **pode reclamar** instâncias Always Free ociosas. O
  critério é, em 7 dias, CPU (p95), rede **e** memória (A1) todas abaixo de 20%. Uma métrica acima
  de 20% basta para não ser considerada ociosa.
- **Este repositório usa 2 OCPU / 12 GB**, exatamente o limite oficial. Não sobra A1 gratuito
  para outra VM.
- **Fim do trial / Pay As You Go:** recursos fora do Always Free criados no trial são parados ao
  fim dele e apagados depois. Em contas PAYG, o que passar do Always Free é **cobrado**. A proteção do script
  limita A1 a `A1_OCPU_LIMIT` / `A1_MEMORY_LIMIT_GB` e o armazenamento a 200 GB.
- **Misturar recursos pagos e gratuitos** é possível, mas a Oracle não recomenda.
- Mantenha backup do boot volume e um budget alert ativo.

---

## 14. Acesso à VM via SSH

1. Pegue o **IP público** em **Compute → Instances → oracle-docker-server → Instance access /
   Primary VNIC → Public IP address**. O workflow não imprime o IP nos logs, de propósito.
2. Conecte com a chave privada correspondente ao `OCI_SSH_PUBLIC_KEY`. O usuário padrão das
   imagens Ubuntu é `ubuntu`:
   ```bash
   ssh -i ~/.ssh/oracle_docker_server ubuntu@<IP_PUBLICO>
   ```
3. Confira a arquitetura (deve aparecer `aarch64`):
   ```bash
   uname -m
   ```
4. Próximos passos sugeridos (fora do escopo desta automação):
   - Atualizar o sistema e ativar atualizações de segurança automáticas (`unattended-upgrades`).
   - Instalar Docker pelos pacotes oficiais para `arm64`.
   - **PostgreSQL sem exposição pública:** publique a porta só em `127.0.0.1` (ex.:
     `127.0.0.1:5432:5432`) ou mantenha o banco só na rede Docker interna. Para acessar do seu
     computador, use túnel SSH:
     ```bash
     ssh -i ~/.ssh/oracle_docker_server -N -L 5432:127.0.0.1:5432 ubuntu@<IP_PUBLICO>
     ```
   - Para publicar serviços web, abra 80/443 **nos dois lugares**: na Security List da subnet e
     no firewall da VM (as imagens Ubuntu da OCI vêm com regras `iptables` que só liberam a porta 22).

---

## 15. Testes e manutenção

### Rodar os testes localmente

Os testes não falam com a Oracle e não criam nada:

```bash
uv venv -p 3.13 .venv
```
```bash
uv pip install --require-hashes -r requirements-dev.lock
```
```bash
.venv/bin/python -m pytest
```

Cobertura: prevenção de duplicatas (RUNNING, PROVISIONING, STOPPED, por tag, em outro compartment,
criação lenta seguida de nova execução, resposta perdida da API), sem capacidade, rate limit,
erros de autenticação, cota e configuração, proteção Always Free, dry run, ausência de segredos
nos logs, escape de anotações e um teste de contrato que confere se os parâmetros enviados são
aceitos pelos métodos reais do SDK `oci`.

### Validar o workflow

```bash
actionlint .github/workflows/oracle-arm-catcher.yml
```

### Atualizar dependências

1. Edite a versão em `requirements.in` (e `pytest` em `requirements-dev.in`).
2. Regenere os locks com hashes:
   ```bash
   uv pip compile requirements.in --generate-hashes --python-version 3.13 --python-platform x86_64-unknown-linux-gnu -o requirements.lock
   ```
   ```bash
   uv pip compile requirements-dev.in --generate-hashes --python-version 3.13 -o requirements-dev.lock
   ```
3. Rode os testes.

As actions estão fixadas por **SHA de commit** (`actions/checkout` v7.0.1 e
`actions/setup-python` v7.1.0). Para atualizar, troque o SHA e o comentário de versão juntos.
Dependabot ou Renovate podem automatizar isso.
