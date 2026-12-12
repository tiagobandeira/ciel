# Modelo Secundário — CIEL

Documentação completa do recurso de modelo secundário: o que é, como funciona,
como configurar e como usar na prática.

---

## O que é o modelo secundário

O CIEL opera com dois modelos distintos com papéis complementares:

| Papel | Modelo | Responsabilidade |
|---|---|---|
| **Orquestrador** | provider de nuvem (padrão) ou modelo local (`/perfil local`) | Recebe o input do usuário, decide quais tools usar, gerencia o loop agêntico |
| **Secundário** | Qualquer API OpenAI-compatible (externo) | Resolve tarefas que exigem raciocínio complexo ou contexto extenso; no perfil local é acionado pela tool `secondary_model` |

O orquestrador **não é substituído** — ele continua no controle. O modelo secundário
é chamado como uma tool quando o orquestrador julga necessário, retorna o resultado,
e o orquestrador decide o que fazer com ele.

---

## Por que ter um modelo secundário

Modelos locais pequenos têm limitações conhecidas:

- Dificuldade com raciocínio em múltiplas etapas interdependentes
- Janela de contexto reduzida
- Qualidade variável em tarefas de código complexo

Em vez de trocar o orquestrador por um modelo maior (mais lento, mais caro),
o CIEL mantém o orquestrador local e leve, delegando apenas o que for necessário
para um modelo externo mais capaz.

**Resultado:** velocidade e economia no dia a dia, com capacidade extra disponível
quando o problema exigir.

---

## Como funciona o fluxo

```
Usuário
  ↓ input
Orquestrador (Gemma4 / Ollama)
  ↓ julga que o problema é complexo
  ↓ chama a tool secondary_model
Tool secondary_model
  ↓ verifica cota da sessão
  ↓ lê ciel_config.json (provider_id, base_url, model)
  ↓ resolve a api_key (env var → secrets.json → ciel_config.json)
  ↓ faz POST para a API (padrão OpenAI-compatible)
Modelo secundário (DeepSeek, GPT-4, Claude, etc.)
  ↓ retorna resposta
Tool secondary_model
  ↓ resposta curta → retorna inline
  ↓ resposta longa → salva em data/user/ e retorna caminho
Orquestrador
  ↓ usa o resultado para continuar o loop
Usuário
  ↓ recebe resposta final
```

### Comportamento observado na prática

Um detalhe não intencional mas valioso: o orquestrador age como
**prompt engineer automático**. O usuário manda algo vago, e o orquestrador
reformula num prompt mais estruturado e detalhado antes de passar ao secundário.

O usuário não precisa saber escrever bons prompts — o orquestrador faz isso
por ele.

---

## Arquivos envolvidos

| Arquivo | Papel |
|---|---|
| `tools/secondary_model.py` | a tool em si — lógica de chamada, cota e resposta |
| `ciel_config.json` | provider ativo — `provider_id`, `base_url`, `model` (sem chave; não commitado) |
| `providers.json` | catálogo de providers conhecidos, usado pelo `/connect` |
| `~/.ciel/secrets.json` | credenciais dos providers configurados — gerenciado por `trust/secrets.py`, fora do repositório |
| `trust/model_manager.py` | lógica de listagem/ativação de provider usada por `/model` |
| `llm/runtime.py` | detecção do Ollama + fallback automático para o provider de nuvem |
| `ciel_config.example.json` | template público de referência (formato legado) |
| `data/secondary_quota.json` | uso em tokens por sessão |
| `data/secondary_limite.json` | último limite que barrou uma chamada (usuário ou provedor) |
| `data/user/secondary_response_*.md` | respostas longas salvas automaticamente |

---

## Fallback automático quando o Ollama não está disponível

O perfil **nuvem é o padrão** e não sonda nem inicia o Ollama. O fallback
acontece quando você pede o perfil local (`--perfil local` ou `/perfil local`):

1. sonda o Ollama (`/api/tags`, timeout curto);
2. se ele não responder, tenta subir `ollama serve` automaticamente
   (`ollama_autostart`, espera até `ollama_start_timeout` segundos);
3. escolhe o modelo local: `--model` explícito, o último `local_model` salvo
   ou o primeiro modelo que roda nesta máquina (nunca um `:cloud` remoto);
4. se o modelo pedido for remoto (`:cloud`), faz uma chamada mínima para
   confirmar que ele realmente responde — aparecer no `/api/tags` não basta;
5. se o serviço continuar fora, **se o modelo não estiver instalado** ou
   **se ele recusar a chamada** (ex.: `HTTP 402 Payment Required` de um modelo
   `:cloud` que deixou de ser gratuito), usa o provider de nuvem já configurado
   e segue a sessão;
6. se não houver provider configurado, mostra as instruções e oferece o
   `/connect` na hora (sem sair do Ciel).

O provider escolhido para o fallback é, nesta ordem:

1. o provider ativo do `ciel_config.json` (o que `/connect` ativa);
2. um provider já conectado em `~/.ciel/secrets.json` (o que `/connect` salva),
   priorizando NVIDIA Build, OpenRouter, Groq e 9router — e, dentro deles,
   modelos gratuitos recomendados (`nemotron`, `glm`, `deepseek`, `qwen`);
3. nada — aí o Ciel explica como configurar e oferece o `/connect`.

Na prática:

```text
O Ollama não respondeu em http://localhost:11434.
Usando o perfil nuvem: nvidia · nemotron-3-ultra-550b-a55b.
Voltar ao local: /perfil local   ·   trocar de provider: /connect
Quando o Ollama voltar, o Ciel retoma o perfil local sozinho.
```

Ou, para o caso do modelo remoto listado mas sem acesso:

```text
O modelo 'gemma4:cloud' está listado no Ollama, mas recusou a chamada (HTTP 402).
Isso costuma acontecer com modelo remoto pago/expirado (ex.: ':cloud').
Usando o perfil nuvem: nvidia · nemotron-3-ultra-550b-a55b.
Escolher outro modelo local: /model --local   ·   fixar a nuvem: /perfil nuvem
```

Não precisa reiniciar a sessão. A cada turno o Ciel reavalia o Ollama: se
ele voltar, o perfil local é retomado automaticamente; se cair no meio de uma
sessão local, o fallback assume depois de duas falhas seguidas (para não
piscar por causa de um timeout isolado).

### Primeiro carregamento do modelo local

Na primeira chamada, o Ollama precisa carregar o modelo na RAM; em CPU isso
pode levar minutos antes do primeiro token. Por isso:

- `local_timeout` (padrão **600s**) vale para a chamada local;
- `local_keep_alive` (padrão **30m**) mantém o modelo carregado entre turnos;
- `local_enxuto` (padrão **true**) usa um prompt curto + ~18 tools essenciais
  no perfil local, reduzindo o prompt de ~14,7k para ~4,8k tokens — é o que
  torna o primeiro turno viável em CPU. Com GPU/máquina forte, use
  `"local_enxuto": false` para o prompt completo e todas as tools;
- o `num_ctx` efetivo acompanha o prompt (~10k no exemplo acima, não 100k),
  então o KV cache alocado é bem menor.

> O `/api/chat` do Ollama é síncrono: ele carrega o modelo, processa o prompt
> e só então gera a resposta. O Ciel não consegue separar "carregando" de
> "processando" nessa chamada; por isso o `local_warmup` carrega o modelo em
> uma thread ao entrar no perfil local, tirando o load do primeiro turno. O
> processamento do prompt continua na primeira mensagem.

### Chaves no `ciel_config.json`

| Campo | Padrão | O que faz |
|---|---|---|
| `fallback_nuvem` | `true` | cai para a nuvem quando o Ollama não atende; `false` restaura o erro bloqueante |
| `ollama_autostart` | `true` | tenta iniciar `ollama serve` quando a URL é local |
| `ollama_start_timeout` | `10` | segundos de espera pelo serviço antes do fallback |
| `ollama_model_check` | `true` | valida modelos remotos (`:cloud`) com uma chamada mínima antes de usar o local |
| `ollama_model_check_timeout` | `10` | timeout dessa chamada de validação |
| `local_timeout` | `600` | timeout de cada chamada ao modelo local (load + prompt + resposta) |
| `local_keep_alive` | `30m` | tempo que o Ollama mantém o modelo carregado entre turnos |
| `local_enxuto` | `true` | prompt curto + tools essenciais no local; `false` usa o prompt/tools completos |
| `local_warmup` | `true` | ao entrar no local, carrega o modelo em segundo plano (thread) |
| `ollama_url` | `http://localhost:11434` | URL do Ollama (também aceita `CIEL_OLLAMA_URL`) |

Para forçar o comportamento antigo (só local, erro se faltar): `"fallback_nuvem": false`.
Para usar a nuvem de propósito, sem tentar o local: `--perfil nuvem` ou `/perfil nuvem`.

### Sem nada configurado

Se o Ollama não estiver disponível e nenhum provider estiver conectado, aparece
um painel com dois caminhos:

- **local:** abrir o Ollama / `ollama serve` e `ollama pull <modelo>`;
- **nuvem (grátis):** `/connect` dentro do Ciel ou `python ciel.py --connect`
  fora dele; escolha NVIDIA Build (gratuito com cota) ou OpenRouter
  (modelos `:free`).

Depois de conectar, a sessão já continua sem reiniciar. O passo a passo
completo está em [Configuração passo a passo](#configuração-passo-a-passo).

---

## Configuração passo a passo

### 1. Escolha um provider

O modelo secundário funciona com qualquer API que siga o padrão OpenAI-compatible.
Opções gratuitas para começar:

| Provider | URL base | Obs |
|---|---|---|
| **NVIDIA Build** | `https://integrate.api.nvidia.com/v1` | Gratuito, vários modelos disponíveis |
| **OpenRouter** | `https://openrouter.ai/api/v1` | Modelos gratuitos com `:free` no nome |
| **9router** | `http://localhost:20128/v1` | Proxy local, requer instalação separada |

### 2. Obtenha uma API key

**NVIDIA Build (recomendado para começar):**
1. Acesse [build.nvidia.com](https://build.nvidia.com)
2. Crie uma conta (sem necessidade de cartão)
3. Gere uma API key no dashboard
4. Escolha um modelo disponível (ex: `deepseek-ai/deepseek-v4-flash-0731`)

### 3. Configure com `/connect`

Dentro do Ciel (CLI ou TUI), rode `/connect` — não precisa mais editar `ciel_config.json` na mão. O comando lista os providers de `providers.json`, você escolhe um número, confirma (ou edita) a URL e o modelo, e cola a API key quando pedido:

```
> /connect

 1  NVIDIA Build       (gratuito, vários modelos disponíveis)
 2  OpenRouter         (modelos gratuitos com :free no nome)
 3  9router            (proxy local)
 4  Custom             (qualquer endpoint OpenAI-compatible)

 Número do provedor (Enter = cancelar): 1

 url: https://integrate.api.nvidia.com/v1

 Modelo (Enter = deepseek-ai/deepseek-v4-flash-0731)
 ❯ 

 obtenha sua chave em: https://build.nvidia.com
 API key (oculta): ****************

 ✓ NVIDIA Build configurado — modelo: deepseek-ai/deepseek-v4-flash-0731
 credenciais salvas em ~/.ciel/secrets.json (chave não exibida)
```

A chave nunca aparece na tela nem é salva em `ciel_config.json` — ela fica em `~/.ciel/secrets.json`, fora do repositório. Providers que não precisam de chave (locais, como o 9router) pulam essa etapa.

> Se você colar a URL completa do endpoint (`https://.../v1/chat/completions`), o Ciel normaliza para a raiz versionada (`https://.../v1`) antes de salvar. Guardar a URL completa faz o código concatenar `/chat/completions` duas vezes e o provider responde 403/404.

> A lista que aparece no `/connect` vem de `providers.json`, na raiz do projeto — a tabela do passo 1 é só um resumo dos mais comuns. Na TUI, `/connect` (ou `F5`) abre o mesmo fluxo como um modal, com os mesmos campos.

### 4. O provider já fica ativo

O `/connect` salva a credencial **e ativa** o provider em `ciel_config.json`.
No perfil nuvem ele vira o orquestrador; no perfil local ele atende a tool
`secondary_model`. Para trocar entre providers já conectados no perfil nuvem,
use `/model`:

```
> /model

  local        gemma4:e2b-it-qat
  secundário   nvidia · deepseek-v4-flash-0731

  providers configurados:
   1  nvidia          deepseek-v4-flash-0731   ← ativo
   2  openrouter      qwen3-235b-a22b:free

  /connect  adicionar ou atualizar provider
```

No **perfil local**, `/model` lista os modelos que estão realmente instalados
no Ollama (modelos `:cloud` remotos ficam de fora) e troca na hora. No
**perfil nuvem**, `/model` lista os providers conectados e ativa um. No
**fallback**, o banner mostra `perfil: nuvem (fallback)` e `/model` lista os
providers; para escolher um modelo local e sair do fallback, use
`/model --local`. Essa separação evita misturar "modelo que roda aqui" com
"modelo que vem de fora":

```text
/perfil local
/model              # modelos do Ollama instalados nesta máquina
/model gemma3:1b    # troca direto

/perfil nuvem
/model              # providers conectados

# fallback ativo (Ollama/modelo local fora)
/model --local      # lista os modelos do Ollama para voltar ao local
```

`/connect` continua disponível no perfil local de propósito: é ele que
configura o provider da tool `secondary_model` (delegação de tarefas
complexas). A diferença é só quem usa o provider: a tool no local, o
orquestrador na nuvem.

> Como a chave não precisa mais ficar em `ciel_config.json` pra usar um provider configurado via `/connect`, o arquivo passou a guardar só `provider_id`, `base_url` e `model` nesse fluxo. Ele continua no `.gitignore` por ser config específica de cada ambiente — e ainda pode guardar a chave direto, se você preferir (ver abaixo).

---

## Parâmetros do ciel_config.json

Os três primeiros são escritos automaticamente pelo `/model` ao ativar um provider; os demais são só pra ajuste fino:

| Campo | Tipo | O que faz |
|---|---|---|
| `provider_id` | string | id do provider ativo (o mesmo usado no `/connect`, ex: `nvidia`, `openrouter`) |
| `base_url` | string | Endpoint da API do provider ativo (raiz versionada, ex.: `https://integrate.api.nvidia.com/v1` — **sem** `/chat/completions`; o Ciel normaliza e remove esse sufixo se ele vier junto) |
| `model` | string | ID do modelo a ser usado |
| `api_key` | string | Chave direto no arquivo — fallback manual, sem passar por `/connect` (ver abaixo) |
| `api_key_env` | string | Nome da variável de ambiente a checar (padrão: `SECONDARY_MODEL_API_KEY`) |
| `timeout` | int | Segundos de espera pela resposta (padrão: 120) |
| `max_tokens_per_session` | int | Cota da sessão em tokens (padrão: 0 = deriva do legado, senão 12.000) |
| `max_chars_per_session` | int | **Legado**: cota em caracteres; convertida por `chars_por_token` |
| `max_response_chars` | int | Respostas maiores que isso são salvas em arquivo (padrão: 8000) |
| `max_tokens` | int | Máximo de tokens na resposta do modelo secundário (padrão: 16384) |
| `files_max_chars` | int | Orçamento total dos `files` no prompt (padrão: 120000) |

### De onde vem a API key

`/connect` é o caminho recomendado, mas não é o único — a tool resolve a chave nesta ordem, parando na primeira que encontrar:

1. Variável de ambiente, com o nome definido em `api_key_env` (padrão `SECONDARY_MODEL_API_KEY`)
2. `~/.ciel/secrets.json`, pelo par `provider_id` + `model` (o que o `/connect` salva)
3. `~/.ciel/secrets.json`, só pelo `provider_id` (se não achar o modelo específico)
4. `api_key` direto no `ciel_config.json`

Então colocar a chave direto no `api_key` do config continua funcionando — é um fallback manual intencional, não uma opção descontinuada, bom pra testar um provider rápido sem cadastrá-lo formalmente com `/connect`. Se nenhuma das quatro opções resolver, a tool retorna erro pedindo pra configurar a variável de ambiente ou adicionar `api_key` no config.

Pra não deixar a chave em disco nenhum (ex: CI, deploy), a variável de ambiente é a opção mais indicada — tem prioridade sobre tudo:

```bash
# Linux/macOS
export SECONDARY_MODEL_API_KEY="nvapi-..."

# Windows (PowerShell)
$env:SECONDARY_MODEL_API_KEY="nvapi-..."
```

---


## Trocando de provider

O provider é intercambiável — não precisa editar nada no código nem no `ciel_config.json` na mão. O fluxo é sempre o mesmo: `/connect` uma vez por provider (salva a credencial em `~/.ciel/secrets.json`), depois `/model` pra escolher qual fica ativo. Como cada provider conectado fica salvo, trocar entre eles depois é só rodar `/model` de novo e escolher outro número — sem passar pelo `/connect` de novo.

Alguns exemplos do que dá pra conectar:

- **OpenRouter** — bom pra testar modelos gratuitos (sufixo `:free` no nome do modelo)
- **9router** — proxy local; se estiver rodando sem exigir autenticação própria, o `/connect` pula direto o campo de API key
- **OpenAI** — `gpt-4o` e outros, com sua chave da OpenAI
- **Custom** — qualquer outro endpoint OpenAI-compatible que não esteja na lista (Anthropic via proxy, Azure OpenAI, etc.) — o `/connect` pede a URL manualmente nesse caso

Pra ver todos os providers já conectados e qual está ativo, rode `/model` a qualquer momento.

---

## Controle de cota

A cota é medida em **tokens**, não em caracteres. A tool guarda o uso por sessão
em `data/secondary_quota.json`:

```json
{
  "70": { "tokens": 1285, "chars": 4200 },
  "71": { "tokens": 358,  "chars": 1100 }
}
```

- Antes da chamada, estima `chars / chars_por_token` (3 por padrão) e recusa se
  `usado + estimado` passar de `max_tokens_per_session` (default **1M** — é
  guarda de custo, não um corte curto; 20k quebrava tarefas grandes);
- depois da chamada, debita o `usage` real do provedor
  (`total_tokens` ou `prompt + completion`), com a estimativa como fallback;
- o painel da sessão e **Ajustes → consumo** avisam em 80%/95%; o bloqueio só
  acontece no teto, para pegar o caso de o orquestrador repetir a mesma chamada
  cara várias vezes;
- arquivo antigo (um int por sessão) continua válido: o valor era em chars e é
  convertido na leitura.

### Quem barrou: você ou o provedor?

O retorno da tool diz explicitamente, e o site mostra o mesmo aviso na sessão
(evento `limite` no SSE) e em **Ajustes → consumo**:

| Origem | Quando | Exemplo |
|---|---|---|
| `usuario` | cota da sessão (`max_tokens_per_session`) | `⚠ limite definido por você: … 900.000 de 1.000.000 tokens — 90%` |
| `provedor` | 429 rate limit, 400 contexto, 402 sem crédito | `⚠ limite do provedor (rate limit): HTTP 429 …` |

O último limite fica em `data/secondary_limite.json` (origem, subtipo, uso,
teto e horário), que é o que a tela de consumo lê.

O `session_id` é injetado automaticamente pelo `run_agent()` em `cli.py`,
seguindo o mesmo padrão das tools RAG — o modelo não precisa passá-lo
explicitamente.

---

## Respostas longas

Quando a resposta do modelo secundário ultrapassa `max_response_chars` (padrão: 8000),
a tool salva automaticamente em `data/user/secondary_response_TIMESTAMP.md`
e retorna o caminho + uma prévia:

```
Resposta completa salva em: data/user/secondary_response_20260823_212950.md

Prévia:
# Implementação do Algoritmo de Dijkstra...
…

Use read_file com o caminho acima para ler a resposta completa.
```

O orquestrador então usa `read_file` para carregar o conteúdo e entregá-lo
ao usuário. Esse fluxo evita entupir o contexto do orquestrador com respostas
muito longas.

---

## Quando o modelo secundário é chamado

O critério de delegação está no `system/core_prompt.md`. O orquestrador
é instruído a chamar `secondary_model` quando identificar:

- Raciocínio em múltiplas etapas interdependentes
- Contexto muito longo para processar com precisão
- Código ou lógica complexa que exige análise profunda
- Falha repetida na mesma tarefa

E a **não** chamar quando:
- A tarefa é simples e as tools disponíveis já resolvem
- A pergunta é factual (use RAG)
- Uma tool específica já cobre o caso

O usuário também pode forçar a delegação explicitamente:
```
Use o modelo secundário para...
```

---

## Degradação graciosa

Se o modelo secundário falhar (API key inválida, timeout, provider fora),
o orquestrador não trava — ele recebe o erro como retorno da tool e
decide por conta própria como continuar, usando as tools disponíveis.

Na prática isso significa que o CIEL funciona normalmente mesmo sem
o modelo secundário configurado. O recurso é uma adição, não uma dependência.

---

## Arquitetura da tool

```python
# tools/secondary_model.py

def run(prompt, session_id, system, save_response) -> str:
    # 1. carrega ciel_config.json (provider_id, base_url, model)
    # 2. verifica cota da sessão (secondary_quota.json)
    # 3. resolve api_key: env var → secrets.json (provider:model) →
    #    secrets.json (provider) → api_key inline no config
    # 4. POST /chat/completions (padrão OpenAI)
    # 5. atualiza cota
    # 6. resposta curta → retorna str
    #    resposta longa → salva em data/user/ → retorna caminho + prévia
```

Parâmetros da tool:

| Parâmetro | Tipo | Padrão | O que faz |
|---|---|---|---|
| `prompt` | str | — | Descrição completa do problema |
| `session_id` | str | `_nosession` | Controle de cota (injetado automaticamente) |
| `system` | str | prompt padrão | Instrução de sistema para o modelo secundário |
| `save_response` | bool | `False` | Força salvar em arquivo mesmo se resposta for curta |
| `files` | list[str] | `[]` | Caminhos para injetar como contexto (PDF/DOCX são extraídos; total limitado por `files_max_chars`) |
| `skill` | str | `""` | Nome da skill em `skills/` a injetar no system prompt |
| `mode` | str | `text` | `text` (markdown) ou `code` (projeto com arquivos separados) |
| `output_dir` | str | `""` | Pasta de destino no modo `code` (vazio = `data/user/<folder>_<timestamp>`) |

---

## Validação do setup

A forma mais rápida é rodar `/model` dentro do Ciel: o painel já mostra se a chave foi encontrada, e sinaliza `(chave não encontrada — use /connect)` quando falta algo.

Pra testar a chamada HTTP isolada, sem passar pelo Ciel:

```bash
python -c "
import json, os, requests
from pathlib import Path
from trust.secrets import secrets as sm

cfg = json.loads(Path('ciel_config.json').read_text())
pid, model, base_url = cfg.get('provider_id'), cfg.get('model'), cfg.get('base_url')
print('Provider:', pid)
print('Model:', model)

api_key_env = cfg.get('api_key_env', 'SECONDARY_MODEL_API_KEY')
api_key = sm.resolve_api_key(pid, model=model, env_var=api_key_env) or cfg.get('api_key', '').strip()
print('API key:', 'OK' if api_key else 'NAO ENCONTRADA')

resp = requests.post(
    base_url.rstrip('/') + '/chat/completions',
    headers={'Authorization': f'Bearer {api_key}', 'Content-Type': 'application/json'},
    json={'model': model, 'messages': [{'role': 'user', 'content': 'responda apenas: ok'}]},
    timeout=30,
)
print('Status:', resp.status_code)
print('Resposta:', resp.json()['choices'][0]['message']['content'])
"
```