# muse-gateway

Gateway local que expõe uma sessão logada do [Muse](https://muse.ai) (Meta)
como uma **API compatível com OpenAI e Anthropic**, com **tool-calling
nativo**, **sessões isoladas** e **visão** — falando o mesmo canal que a
extensão Chrome oficial usa.

Idioma: [English](README.md) | **Português (BR)**

![OpenCode dirigindo o muse-gateway: lendo um arquivo com bug, corrigindo com uma edição guiada pela Muse e rodando os testes até passar — sessão real, sem mock](docs/opencode-demo.gif)

![demo do muse-gateway: health check, chat em streaming e tool call nativa capturados de ponta a ponta](docs/demo.gif)

![CI](https://github.com/Echiiiro453/muse-gateway/actions/workflows/ci.yml/badge.svg)
![Python 3.11+](https://img.shields.io/badge/python-3.11%2B-blue)
![License: MIT](https://img.shields.io/badge/license-MIT-green)
![Status: experimental](https://img.shields.io/badge/status-experimental-orange)

## Funcionalidades

| Recurso | Detalhes |
|---|---|
| API compatível com OpenAI | `POST /v1/chat/completions` (stream + JSON), `GET /v1/models` |
| API compatível com Anthropic | `POST /v1/messages` (stream + JSON), `POST /v1/messages/count_tokens` |
| Tool-calling nativo | O modelo invoca tools pelo protocolo `device_commands` / `client.invoke` do daemon — sem prompt injection, sem emulação |
| Isolamento de sessões | Cada conversa ganha sua sessão Muse e conexão dedicada (validado com subagents paralelos, zero cross-bleed) |
| Confiabilidade de turno | Injeção de disciplina de agente + turnos de recuperação automáticos quando o modelo encerra o turno num preâmbulo em vez da resposta |
| Visão | Imagens nas mensagens viram items multimodais nativos; o modelo enxerga de verdade |
| Dashboard ao vivo | `GET /live` (HTML, refresh 1s) — veja o que o modelo está fazendo agora: fase, TTFT, chunks, tool calls, eventos crus do daemon |
| Pré-aquecimento | Conexões standby **com sessões vazias pré-materializadas** ficam quentes em background; as conversas que chegam herdam as duas — sem handshake TLS + Noise, sem round-trips de `open_session` |
| Segurança local | Bind em loopback, API key obrigatória, sem CORS, allowlist de Host |
| Health check | `GET /healthz` com estatísticas do pool |

Funciona com qualquer ferramenta que fale os protocolos OpenAI ou Anthropic:
[OpenCode](https://opencode.ai), Claude Code, os SDKs OpenAI/Anthropic, curl,
etc.

## Como funciona

```mermaid
flowchart LR
    C["Agentes / harnesses<br/>OpenCode · Claude Code · SDKs OpenAI/Anthropic"]

    subgraph GW["muse-gateway · 127.0.0.1:18081"]
        AUTH["GatewayGuard<br/>bind loopback · Bearer/x-api-key · allowlist de hosts"]
        POOL["ConnPool (max_conns=6)<br/>1 conversa = 1 conexao dedicada<br/>standby pre-aquecida com sessoes pre-materializadas"]
        RESC["Maquinaria de resgate de turnos<br/>retry vazio · nudges · reannouncer"]
        KEEP["Loop de keepalive de cookies<br/>rotaciona cookies de sessao a cada 600s"]
    end

    subgraph M["Backend Meta Muse (muse.ai)"]
        TOK["/api/hatch/token<br/>auth_token ~25 min"]
        WS["wss:// handshake Noise_XX_25519<br/>RPC protobuf: chat/subscribe · register-capabilities ·<br/>chat/stream · client.invoke ⇄ invoke-result (tools nativas)"]
    end

    C -->|"protocolo wire OpenAI / Anthropic"| AUTH
    AUTH --> POOL
    POOL --> RESC
    POOL -->|"refresh preguicoso + keepalive"| TOK
    POOL -->|"frames protobuf criptografados — sem browser, sem Chromium"| WS
    KEEP -.->|"/api/session"| M
```

Fluxo bruto do protocolo:

```
Sessao do browser (cookies)
        |
        v
GET  https://muse.ai/api/session          -> id da VM dedicada
POST https://muse.ai/api/hatch/token       -> auth_token (~25 min)
        |
        v
ConnPool (ate MUSE_MAX_CONNS=6 conexoes dedicadas — 1 conversa = 1 conexao)
  |- wss://hatch.metaaivm.com/v1/noise?vm_id=...&auth_token=...&app_id=hatch-web&app_version=2
     Noise_XX_25519_AESGCM_SHA256           -> handshake de 3 mensagens
     RPC protobuf (ServiceFrame / ServiceRequest / NoiseTransportFrame com chunks)
       |- POST /chat/subscribe              -> stream de eventos NDJSON (global + por sessao)
       |- POST /client/register-capabilities -> toolset da conversa (device_commands)
       |- POST /chat/stream                 -> turno do chat (sessao isolada)
       |      evento NDJSON: client.invoke {command_id, invoke_id, params_json}
       |      (o modelo decide chamar a tool — roteado pra conexao dona do turno)
       |- POST /client/invoke-result        -> devolve o resultado pela mesma conexao
        |
        v
http://127.0.0.1:18081
  POST /v1/chat/completions   (OpenAI, stream + JSON, tool_calls nativos)
  POST /v1/messages           (Anthropic, stream + JSON, tool_use nativos)
  POST /v1/messages/count_tokens
  GET  /v1/models | GET /healthz (inclui estatisticas do pool)
```

## Inicio rapido

### 1. Exporte os cookies da sua sessao

Faca login no web app do Muse no browser e exporte os cookies em formato
Netscape (ex.: extensao "Get cookies.txt LOCALLY"). Mantenha apenas os
cookies dos dominios `muse.ai` / `hatch` e salve como `cookies-muse.txt` na
raiz do projeto.

Esse arquivo da acesso total a sua conta. Nunca compartilhe, nunca comite.

### 2. Instale e rode

```bash
python -m venv .venv
.venv\Scripts\activate        # Windows (ou: source .venv/bin/activate)
pip install -r requirements.txt

python server.py --port 18081
```

No primeiro boot o gateway gera uma API key aleatoria, persiste em
`gateway-api-key.txt` e a imprime uma unica vez quando recem-gerada em
terminal interativo (nunca vai para saida capturada/logada). Todo request
precisa envia-la como `Authorization: Bearer <key>` (estilo OpenAI) ou
`x-api-key: <key>` (estilo Anthropic).

### 2b. Iniciar automaticamente no Windows (opcional)

`scripts/start_gateway.cmd` roda o gateway com a saida redirecionada para
`%LOCALAPPDATA%\muse-gateway\gateway.log` (rotaciona em ~10 MB), pronto
para o Agendador de Tarefas. Ele espera o venv um diretorio acima do repo;
sobrescreva com a variavel de ambiente `MUSE_GW_PYTHON`. Registre a tarefa
de logon:

```powershell
$action    = New-ScheduledTaskAction -Execute "<repo>\scripts\start_gateway.cmd" `
                                      -WorkingDirectory "<repo>"
$trigger   = New-ScheduledTaskTrigger -AtLogOn
$principal = New-ScheduledTaskPrincipal -UserId "<usuario>" -LogonType Interactive
$settings  = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries `
              -DontStopIfGoingOnBatteries -ExecutionTimeLimit ([TimeSpan]::Zero) `
              -MultipleInstances IgnoreNew -RestartCount 3 `
              -RestartInterval (New-TimeSpan -Minutes 1)
Register-ScheduledTask -TaskName "muse-gateway" -Action $action -Trigger $trigger `
                       -Principal $principal -Settings $settings -Force
```

`ExecutionTimeLimit ([TimeSpan]::Zero)` importa: o default do Agendador
(72 h) mataria um gateway de longa vida. `MultipleInstances IgnoreNew`
evita colisao entre um run manual e o agendado.

### 2c. Docker (qualquer SO)

Roda o gateway em container; requer Docker com Compose v2. Exporte os cookies
da sua sessao Muse como no passo 1 e salve como `cookies-muse.txt` na raiz do
projeto (ou aponte `MUSE_COOKIES` para outro caminho no host). O arquivo e
montado como volume somente-leitura em `/app/cookies-muse.txt` — ele **nunca**
e copiado para a imagem, e o gateway recarrega no proximo request.

O arquivo de cookies da acesso total a sua conta Muse. Nunca compartilhe,
nunca commite.

```bash
docker compose up -d --build
```

A porta e publicada apenas no loopback (`127.0.0.1:18081`): o gateway fica
acessivel somente desta maquina. No primeiro boot o gateway gera uma API key
aleatoria em `/app/state/gateway-api-key.txt` (volume nomeado `gateway-state`,
que tambem preserva `sessions.json` e os UUIDs de devices pareados entre
`docker compose down` e rebuilds). O stdout do container nao e TTY, entao a
key nunca aparece nos logs; leia com:

```bash
docker compose exec gateway cat /app/state/gateway-api-key.txt
```

### 3. Use

SDK OpenAI (Python):

```python
import json
from openai import OpenAI

client = OpenAI(base_url="http://127.0.0.1:18081/v1",
                api_key=open("gateway-api-key.txt").read().strip())
tools = [{
    "type": "function",
    "function": {
        "name": "read_file",
        "description": "Le um arquivo de texto na maquina do usuario.",
        "parameters": {"type": "object",
                       "properties": {"path": {"type": "string"}},
                       "required": ["path"]}}}]

messages = [{"role": "user", "content": "Leia C:\\temp\\notas.txt."}]
while True:
    resp = client.chat.completions.create(
        model="muse", messages=messages, tools=tools)
    msg = resp.choices[0].message
    if not msg.tool_calls:
        print(msg.content)
        break
    messages.append(msg)
    for tc in msg.tool_calls:
        result = open(json.loads(tc.function.arguments)["path"],
                      encoding="utf-8").read()
        messages.append({"role": "tool", "tool_call_id": tc.id,
                         "content": result})
```

Visao (multimodal):

```python
messages = [{
    "role": "user",
    "content": [
        {"type": "text", "text": "O que tem nesta imagem?"},
        {"type": "image_url",
         "image_url": {"url": "data:image/png;base64,<base64>"}},
    ],
}]
```

OpenCode (`~/.config/opencode/opencode.json`):

```json
{
  "provider": {
    "muse": {
      "npm": "@ai-sdk/openai-compatible",
      "name": "Muse Gateway",
      "options": {"baseURL": "http://127.0.0.1:18081/v1",
                  "apiKey": "<conteudo de gateway-api-key.txt>"},
      "models": {
        "muse": {"name": "Muse", "tool_call": true,
                 "limit": {"context": 200000, "output": 32768}}
      }
    }
  }
}
```

Claude Code:

```bash
export ANTHROPIC_BASE_URL=http://127.0.0.1:18081
export ANTHROPIC_API_KEY=$(cat gateway-api-key.txt)
claude
```

Codex (Responses API — `/v1/responses`, stream + tools incl.
`apply_patch`):

```toml
# ~/.codex/muse.config.toml
model_provider = "muse"
model = "muse"
model_context_window = 128000
model_max_output_tokens = 16384
```

```toml
# ~/.codex/config.toml
[model_providers.muse]
name = "muse"
base_url = "http://127.0.0.1:18081/v1"
wire_api = "responses"
env_key = "MUSE_GATEWAY_API_KEY"
```

```bash
export MUSE_GATEWAY_API_KEY=$(cat gateway-api-key.txt)
codex --profile muse
```

O `user` que voce manda (ou `prompt_cache_key`) semeia a chave da
conversa; sem nenhum identificador cada request roda stateless (seguro
— o Codex reenvia o history completo a cada turno). Limitacoes
conhecidas do protocolo Responses estao na secao 8 da spec do bridge:
toolset congelado durante a continuation de tool result,
`parallel_tool_calls: false` e `tool_choice: "none"` nao honrados, e
schemas de funcao achatados pelo backend.

## Configuracao

| Flag / Env | Default | Descricao |
|---|---|---|
| `--session` / `MUSE_SESSION` | `auto` | `auto` (sessao + conexao isoladas por conversa), `primary` (sessao primaria da conta) ou UUID de sessao fixa |
| `--cookies` / `MUSE_COOKIES` | `cookies-muse.txt` | Caminho do arquivo de cookies Netscape |
| `--host` | `127.0.0.1` | Host de escuta (nao exponha fora do loopback) |
| `--port` / `PORT` | `18081` | Porta HTTP |
| `--api-key` / `MUSE_API_KEY` | gerada, persistida em `gateway-api-key.txt` | API key do gateway |
| `MUSE_MAX_CONNS` | `6` | Maximo de conexoes simultaneas no pool |
| `MUSE_DEVICE_NAME` | `muse-gateway` | Nome de exibicao do device nas configuracoes do Muse |
| `MUSE_IDLE_CLOSE` | `900` | Segundos antes de fechar conexoes idle do pool (o node fica offline quando sem uso; a conexao standby pre-aquecida fica isenta) |
| `MUSE_PREWARM` | `1` | Mantem conexoes standby pre-aquecidas (TLS + Noise + sessao vazia feitos em background); as conversas que chegam herdam — remove ~3-5s do TTFT do 1o turno. `0` desliga |
| `MUSE_PREWARM_N` | `2` | Quantidade de conexoes standby. `2` cobre o padrao do OpenCode: o 1o run de uma sessao dispara geracao de titulo (sem tools) e o request principal juntos — cada um herda uma |
| `MUSE_AGENT_DISCIPLINE` | `1` | Injeta bloco de disciplina de agente no system de todo prompt (impede turnos de preambulo sem acao; use `0` para desativar) |
| `MUSE_KEEPALIVE_S` | `600` | Segundos entre renovacoes da sessao de cookies (`GET /api/session`, cookies rotacionados mergeados de volta no arquivo atomicamente). `0` desliga |
| `MUSE_SSE_KEEPALIVE_S` | `15` | Segundos entre comentarios SSE `: keepalive` enquanto espera o primeiro token. `0` desliga |
| `MUSE_PRESENCE` | `0` | Node pareado de presenca persistente (acesso read-only a arquivos para chats do muse.ai web/app) — `1` ativa. Veja "Presenca persistente" abaixo |
| `MUSE_PRESENCE_ROOTS` | seu `Downloads` | Allowlist de raizes (separadas por `;`) para os comandos de arquivo do node de presenca |

`GET /healthz` (exige a API key) devolve status da VM, estado do Noise e
estatisticas do pool. `GET /debug/tasks` (mesma API key) despeja as stacks
das tasks asyncio suspensas e o estado de cada entrada do pool — use para
diagnosticar handlers travados.

## Presenca persistente (node pareado read-only)

Com `MUSE_PRESENCE=1` o gateway mantem um node pareado dedicado sempre
online (`muse-gateway-presence`, fora do pool de conexoes) registrado com
comandos somente-leitura: `list_dir`, `stat`, `read_text`, `zip_list`,
`zip_read_text` (zips sao processados em memoria — nunca extraidos para
disco). Conversas no muse.ai (web/app) passam a ler pastas permitidas do
seu PC via roteamento de dispositivos pareados da Meta — nenhuma conversa
precisa passar pelo gateway, e o node fica online mesmo idle
(reconexao automatica com backoff).

Modelo de seguranca — a contencao mora no executor: allowlist de raizes
(`MUSE_PRESENCE_ROOTS`, separadas por `;`; default: seu `Downloads`),
denylist de segredos (`.env*`, cookies, `.ssh`, perfis de browser...
rejeitados inclusive via symlink), caps de bytes e protecao anti
zip-bomb, rate-limit de 30 invokes/min, timeout de 10s, uma linha de
auditoria por invoke e contadores `presence_invokes` /
`presence_denied` no `/healthz`. Shell e escrita nunca sao registrados
nesse node — se escrita algum dia entrar, sera outro node, outra flag,
outra decisao. `MUSE_PRESENCE=0` (default) desliga tudo.

## Tool-calling nativo

O Muse tem um protocolo nativo de client-side tools (o mesmo canal que a
extensao Chrome oficial usa):

1. O cliente registra schemas de comandos em
   `POST /client/register-capabilities` -> `capabilities.device_commands`,
   com um UUID persistente de node (o daemon pareia isso como um "device" da
   sua conta, visivel em Settings como `muse-gateway #N`).
2. As tools registradas entram no catalogo de ferramentas do modelo — sem
   prompt injection, sem conflito com a persona.
3. Quando o modelo quer uma tool, o daemon emite `client.invoke` no stream:
   `{"command_id": "read_file", "invoke_id": "<uuid>", "params_json": "{...}"}`.
4. O gateway traduz para `tool_calls` (OpenAI) / `tool_use` (Anthropic) e
   devolve pro cliente.
5. O cliente executa a tool na maquina local e devolve o resultado.
6. O gateway responde o daemon com `POST /client/invoke-result` pela MESMA
   conexao — o modelo continua o turno ate a resposta final (podendo chamar
   mais tools).

O `invoke_id` vira o `tool_call_id` — loops de agente multi-passo funcionam
de forma natural.

## Isolamento de sessoes

O reverse-engineering comprovou que os eventos `client.invoke` roteiam **por
conexao, nao por sessao**: com turnos paralelos numa unica conexao, um
listener pode "roubar" o invoke do outro. A solucao (validada
experimentalmente):

- Cada conversa (chave estavel `conv_key` derivada de system + primeira
  mensagem user, persistida em `sessions.json`) ganha sua sessao Muse,
  materializada em ~1s via `chat/stream` descartavel + `chat/cancel`, e uma
  conexao dedicada do pool com node UUID proprio (`gateway-nodes.json`,
  eviction LRU de entradas idle).
- O `invoke-result` sempre sai pela conexao que recebeu o invoke; se essa
  conexao caiu, o gateway faz fallback para uma rodada nova com o historico
  achatado.
- Invokes pendentes expiram apos 360s.

Subagents paralelos do OpenCode foram validados com segredos distintos em
memoria e resultados de tools distintos — zero cross-bleed.

## Confiabilidade de turno (defesa anti-preambulo)

Um modo de falha recorrente em loops de agente: apos receber os resultados
das tools, o modelo encerra o turno com um anuncio curto ("Vou ler o
arquivo...") em vez da resposta final, ou com silencio. O harness ve uma
mensagem de assistente completa e o loop morre. O gateway se defende com
tres camadas:

1. **Disciplina de agente** (ativa por padrao, `MUSE_AGENT_DISCIPLINE=0`
   desativa): bloco injetado no system de todo prompt afirmando que o turno
   deve terminar com o entregavel em si, nunca com a intencao.
2. **Lembrete de turno**: diretriz curta apendada ao final de todo prompt
   achatado — o modelo pondera o fim do contexto mais que o inicio.
3. **Nudge de recuperacao** (automatizado): quando um turno pos-tool-results
   termina sem tool calls e com texto vazio, com menos de 250 chars, ou com
   menos de 400 chars casando um padrao de preambulo, o gateway emite ate 2
   turnos extras na MESMA sessao Muse pedindo o resultado final (o prompt e
   idempotente — "se ja entregou, repita integralmente" — entao um
   falso-positivo numa resposta legitimamente curta so a repete). O texto
   recuperado e entregue cru, substituindo o anuncio velho, e pings de
   keep-alive SSE seguram a conexao do cliente durante os turnos extras.

O texto do turno de recuperacao e entregue deliberadamente SEM o filtro de
marker de tool-call: turno completado + texto = entregavel. Filtrar
relatorios recuperados inteiros causou um bug em que um relatorio que
apenas mencionasse o protocolo de tools (`toolcall:`) em qualquer ponto do
corpo era engolido integralmente e em silencio — o stream do cliente
terminava limpo com so o anuncio, sem erro em lugar nenhum.

## Visao

O `chat/stream` aceita `items` multimodais junto com o `message`:

```json
{"type": "image", "mime_type": "image/png", "data_base64": "<base64>", "filename": "foto.png"}
```

As imagens sao ingeridas na media library da VM e o modelo as ve. O gateway
extrai imagens dos formatos OpenAI (`image_url` com data URL ou URL remota) e
Anthropic (`image` block base64); as imagens da ultima mensagem user viram
items nativos, as antigas viram placeholders no historico achatado (a sessao
Muse ja lembra delas). URLs remotas sao baixadas no server; imagens inline
tem limite de ~10 MB.

## Seguranca

O gateway expoe sua sessao Muse inteira, entao ele vem travado por padrao:

1. **Bind em loopback** — escuta apenas em `127.0.0.1`.
2. **API key obrigatoria** — `Authorization: Bearer` / `x-api-key`, segredo
   aleatorio de 24 bytes persistido localmente, comparacao timing-safe.
3. **Sem CORS** — um site malicioso aberto no seu browser nao consegue ler
   respostas do gateway via `fetch`.
4. **Allowlist de Host** — requests com `Host` estranho (DNS rebinding) sao
   rejeitados com 403.
5. **Rejeicao de invokes cross-app** — o daemon pareia os nodes do gateway
   como "devices" da conta visiveis a outros clientes da mesma conta (ex.: o
   agente web do Muse). Se um evento `client.invoke` trouxer um `session_id`
   proprio que nao bate com a sessao do turno atual, o invoke e rejeitado e
   logado. Invokes legitimos do turno batem, barrando apenas invokes de fora.
6. **Fechamento de conexoes idle** — conexoes do pool sem uso por
   `MUSE_IDLE_CLOSE` segundos (default 900) sao fechadas por um sweeper que
   roda a cada 60s (nao fecha conexoes com invoke pendente ou turno em voo,
   nem a standby pre-aquecida).
   Sem conexao viva, o node fica offline na conta, diminuindo a janela de
   execucao cross-app. A conexao reabre on-demand na proxima conversa com
   re-registro automatico das tools.
7. **Guarda contra dump de memoria** — o backend do Muse cura uma memoria
   persistente sobre a conta (~400 KB observados: identidade, infraestrutura,
   estado de projetos) e a injeta em **toda sessao autenticada**, independente
   do cliente ou conversa que a originou. A disciplina obrigatoria injetada em
   todo prompt classifica essa memoria como estado interno e proibe o modelo
   de despeja-la, enumera-la ou resumi-la — mesmo sob pedido direto,
   "auditoria" ou insistencia (continua permitido usa-la para contextualizar
   a tarefa atual). **Importante:** essa defesa e a nivel de prompt, nao uma
   garantia absoluta — a Meta guarda essa memoria no servidor deles e o
   gateway nao consegue apaga-la. Se privacidade importa, use uma conta
   dedicada sem historico pessoal pro gateway, e gerencie as memorias salvas
   pelo proprio app web do Muse.
8. **Sem acumulacao de sensibles na memoria** — a mesma disciplina instrui o
   modelo a nao salvar na memoria dados financeiros, credenciais, numeros de
   documentos/cartoes, dados de saude ou identificadores completos, a menos
   que voce peca explicitamente para lembrar daquele item.

`/docs`, `/redoc` e `/openapi.json` estao desativados.

## Estrutura do projeto

| Arquivo | Papel |
|---|---|
| `server.py` | App FastAPI: ConnPool, endpoints OpenAI + Anthropic, auth, health, visao |
| `muse/noise.py` | Noise XX (AESGCM/SHA256) — porta fiel da implementacao da extensao |
| `muse/proto.py` | Protobuf minimo dos frames `hatch.noise` + chunking |
| `muse/transport.py` | RPC sobre Noise: request/response, body chunks, reassembly |
| `muse/client.py` | Token, wake, WebSocket, handshake, dispatcher, materializacao de sessao, chat/continue_turn, registro de tools por conexao, invoke-result |
| `muse/bridge.py` | Conversao de schemas OpenAI/Anthropic, normalizacao/achatamento de historico, extracao de imagens |
| `opencode.example.json` | Exemplo de configuracao de provider do OpenCode |
| `sessions.json` | Mapa persistido `conv_key -> sessao` (runtime, local) |
| `gateway-nodes.json` | UUIDs fixos dos slots do pool (runtime, local) |
| `gateway-api-key.txt` | API key local (runtime, local) |

Arquivos runtime com dados da conta ficam fora do versionamento
(.gitignore) — mantenha-os fora do controle de versao.

## Notas de protocolo (reverse engineering)

- **Handshake**: `Noise_XX_25519_AESGCM_SHA256` com idiossincrasias: `h`
  inicia com `SHA256(pad32(nome) || "")`; `mixKey` recria o CipherState
  (nonce reseta); nonce AESGCM = 4 bytes zero + contador big-endian; payload
  da mensagem 1 em plaintext; mensagem 3 = chave estatica cifrada + payload
  vazio.
- **Framing**: `ServiceFrame{stream_id, request}` ->
  `ServiceRequest{service: 0, payload}` -> chunks de 65489 bytes como
  `NoiseTransportFrame` -> 1 mensagem WS cifrada cada.
- **Chat**: `POST /chat/subscribe` (global p/ tools + por sessao, SEM os
  campos `after_*_seq`) -> `POST /chat/stream` -> deltas NDJSON
  (`delta.text_append`, `delta.message_done`).
- **Materializacao de sessao**: `chat/stream` com UUID inedito cria a sessao
  na hora; `chat/cancel` logo depois encerra o turno descartavel de forma
  limpa (~1s).
- **Tool-calls**: `device_commands` (canal do modelo) — NAO
  `hatch_app_commands` (so UI do web app). O registro exige subscribe global
  previo na MESMA conexao; capabilities sao amarradas ao conn_id no daemon,
  entao reconexao exige re-registro. O `client.invoke` roteia por
  conexao/node, nao por sessao — a razao do pool de conexoes. Timeout do
  invoke: ~125s (lado daemon).
- **Continuacao pos-invoke**: `delta.message_done` INTERMEDIARIO (texto ==
  pre-invoke) -> `message_start` -> deltas finais -> `message_done` final cujo
  `transcript` e o fallback autoritativo de texto.
- **VM dorminhoca**: VM idle devolve WS 502; `POST /api/hatch/vm/wake` acorda
  (o client faz sozinho; acordar pode demorar minutos).
- **zstd**: evitado enviando `Accept-Encoding: identity`.
- **Headers**: `x-app-id`, `x-request-id` injetados por request;
  `Authorization`/`Cookie` sao proibidos dentro do tunel Noise.
- **Dedupe**: as subscriptions global e de sessao entregam linhas NDJSON
  byte-identicas; o client deduplica por linha.
- **Gotchas do ai-sdk**: `asyncio.wait_for(agen.__anext__(), ...)` CANCELA o
  generator no timeout — use `asyncio.wait` com task reutilizada. Tool-result
  no ai-sdk v7 precisa de `output: {type: "text", value}` — string crua faz o
  SDK omitir `content`.

## Performance

O backend da Muse domina a latencia: o time-to-first-token observado variou de
~1 s a ~16 s entre sessoes (o proprio think time do modelo; varia bastante). O
gateway em si adiciona overhead de streaming na casa das dezenas de
milissegundos. Meça na sua instancia:

```bash
python scripts/bench_latency.py --rounds 5
```

O script reporta TTFT, tempo total e contagem de chunks SSE por round, com
min/mediana/p95/max e um overhead estimado do gateway relativo a um baseline
configuravel do backend.

Para testes de campo usando o muse **como subagente** (missoes longas
multi-etapa, subagents paralelos, canarios de contaminacao cruzada, probes de
memoria do backend), veja [docs/agent-battery.md](docs/agent-battery.md) —
inclui os resultados medidos em 15/12/2026 (3/3 agentes paralelos, zero
contaminacao, um resgate de turno transparente).

## Limitacoes conhecidas

- Saturacao do pool: acima de `MUSE_MAX_CONNS` turnos ativos simultaneos (ou
  invokes pendentes), novas conversas recebem erro ate liberar um slot.
- Reconexao no meio de um turno de tool invalida o invoke pendente no daemon;
  o gateway cai em fallback para uma rodada nova com historico achatado.
- Invokes sem resposta expiram apos 360s (o daemon tem timeout proprio de
  ~125s).
- Campos de uso de tokens (`prompt_tokens` / `input_tokens`) retornam `0`.
- Imagens de mensagens antigas do historico nao sao re-enviadas (a sessao
  Muse ja lembra delas; viram placeholders no prompt achatado).
- Nome do modelo: `muse` (qualquer outro nome e aceito e mapeado).

## Legal / uso responsavel

Projeto pessoal **nao oficial e experimental**. Nao tem afiliacao, apoio ou
endosso da Meta. Autentica com a sua propria sessao logada e pode conflitar
com os termos de uso do servico; use por sua conta e risco, apenas com sua
conta, e nao use para sobrecarregar ou abusar do servico. Arquivos locais
sensiveis (`cookies-muse.txt`, `gateway-api-key.txt`) jamais devem ser
compartilhados ou commitados.

## Licenca

[MIT](LICENSE)
