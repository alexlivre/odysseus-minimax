# Design: Integração Nativa MiniMax no Odysseus

**Versão:** 1.0 | **Data:** 2026-06-26

## Visão Geral

Integrar a API MiniMax (texto e imagem) nativamente no Odysseus, suportando ambos os domínios:
- `api.minimax.io` — endpoint global (internacional)
- `api.minimaxi.com` — endpoint China (regiões diferentes, chaves diferentes)

Ambos usam o mesmo formato de API. A diferença é apenas a URL base e a chave de API.

## Escopo

### Incluído
1. **Provider detection** — Reconhecer `minimax.io` e `minimaxi.com` como provider `"minimax"`
2. **Provider label** — Mostrar "MiniMax" em mensagens de erro e UI
3. **Imagem nativa** — Branch no MCP server para formato `image-01` (aspect_ratio, seed, n=1-9)
4. **Tratamento de erros** — Códigos específicos MiniMax (1002, 1026, 2056, etc.)
5. **Auto-detection** — Modelos MiniMax como candidatos

### Não incluído
- Endpoint Anthropic-compatível (usuário escolheu OpenAI)
- Novos MCP servers
- Mudanças no frontend
- Alterações no banco de dados

## Arquitetura

### Parte 1: Texto (LLM)

**O que já funciona (sem alterações):**
- Auth: `Authorization: Bearer` (mesmo padrão OpenAI)
- URL: `/v1/chat/completions` (mesmo path OpenAI)
- Streaming: SSE OpenAI-compatible
- Thinking: `` tags (já em `_THINKING_MODEL_PATTERNS`)
- Tool parsing: XML `<minimax:tool_call>` (já em `tool_parsing.py`)

**Alterações necessárias:**

#### `src/llm_core.py`

1. `_detect_provider()` (linha 649) — Adicionar:
   ```python
   if _host_match(url, "minimax.io") or _host_match(url, "minimaxi.com"):
       return "minimax"
   ```

2. `_provider_label()` (linha 750) — Adicionar:
   ```python
   if _host_match(url, "minimax.io") or _host_match(url, "minimaxi.com"):
       return "MiniMax"
   ```

3. Tratamento de erros — Adicionar lógica para códigos MiniMax no response parsing:
   - `1002` → rate limit (retry com backoff)
   - `1026` → prompt sensível (mensagem clara)
   - `2056` → quota 5h (erro fatal)

#### `src/endpoint_resolver.py`

1. `build_models_url()` (linha 213) — Para `"minimax"`, retornar `/v1/models`:
   ```python
   if provider == "minimax":
       return _append_endpoint_path(base, "/v1/models")
   ```

### Parte 2: Imagem (`image-01`)

#### `mcp_servers/image_gen_server.py`

Branch completa para formato MiniMax:

**Detecção:**
```python
# Se o endpoint contains "minimax.io" ou "minimaxi.com" → branch MiniMax
# Senão → branch OpenAI (atual)
```

**Endpoint:**
- Atual: `{base}/images/generations`
- MiniMax: `{base}/v1/image_generation`

**Payload:**
```python
# OpenAI (atual)
payload = {"model": model_id, "prompt": prompt, "n": 1, "size": size}

# MiniMax (novo)
payload = {
    "model": "image-01",
    "prompt": prompt,
    "aspect_ratio": aspect_ratio,  # "1:1", "16:9", "4:3", etc.
    "response_format": "base64",   # sempre base64 (URLs expiram em 24h)
    "n": n,                         # 1-9
    "seed": seed,                   # opcional
    "prompt_optimizer": False,      # opcional
}
```

**Resposta:**
```python
# OpenAI (atual)
images = data.get("data", [])
img = images[0]
b64 = img.get("b64_json")

# MiniMax (novo)
images = data.get("data", {}).get("image_base64", [])
b64 = images[0]
status_code = data.get("base_resp", {}).get("status_code")
```

**Parâmetros suportados:**
- `prompt` (obrigatório, máx 1500 chars)
- `aspect_ratio`: `"1:1"`, `"16:9"`, `"4:3"`, `"3:2"`, `"2:3"`, `"3:4"`, `"9:16"`, `"21:9"`
- `response_format`: sempre `"base64"`
- `n`: 1-9 (otimização: 9 imagens em ~18s vs ~144s sequencial)
- `seed`: para reprodutibilidade
- `prompt_optimizer`: otimização automática

**Tratamento de erros MiniMax:**
- `base_resp.status_code == 0` → sucesso
- `1002` → rate limit (retry 60s)
- `2056` → quota 5h (fatal, mensagem clara)
- `1026` → prompt sensível
- `2045` → growth limit (retry 30s)

**Timeout:**
- `n=1-3`: 60s
- `n=4-9`: 120s (imagens maiores levam mais tempo)

#### `src/settings.py`

Adicionar candidatos de auto-detect:
```python
# Na lista de image model candidates
for candidate in ("image-01", "gpt-image-1.5", "gpt-image-1", "dall-e-3"):
```

## Fluxo de Dados

### Texto
```
Usuário → Chat UI → chat_routes.py → agent_loop.py → llm_core.py:stream_llm()
  → _detect_provider("api.minimax.io") → "minimax"
  → Path OpenAI-compatible (já funciona)
  → Streaming SSE → Frontend
```

### Imagem
```
Usuário → "Generate image" → agent_loop.py → tool_execution.py
  → image_gen_server.py:call_tool()
  → Detecta "minimax.io" → branch MiniMax
  → POST {base}/v1/image_generation (formato MiniMax)
  → Recebe base64 → Salva em GENERATED_IMAGES_DIR
  → Retorna URL para o frontend
```

## Segurança

- API Keys: Gerenciadas pelo sistema `ModelEndpoint` existente (Fernet encryption)
- Prompt injection: MiniMax tem filtro `status_code: 1026` — mensagem clara para o usuário
- Imagens: Sempre `response_format: "base64"` para evitar expiração de URLs

## Performance

- Texto: Sem impacto (path OpenAI já otimizado)
- Imagem: `n=9` gera 9 imagens em ~18s (vs ~144s fazendo 9 chamadas separadas)
- Caching: MiniMax tem passive caching automático

## Testes

### Unitários
- `_detect_provider()` com URLs `api.minimax.io` e `api.minimaxi.com`
- `_provider_label()` retorna "MiniMax"
- Parsing de resposta MiniMax (texto e imagem)
- Tratamento de erros MiniMax

### Integração
- Chat com MiniMax M3 via OpenAI-compatible
- Geração de imagem com `image-01`
- Streaming com thinking tags
- Tool use com XML format

## Arquivos Afetados

| Arquivo | Mudanças | Complexidade |
|---|---|---|
| `src/llm_core.py` | `_detect_provider()` + `_provider_label()` + error codes | Baixa |
| `src/endpoint_resolver.py` | `build_models_url()` para minimax | Baixa |
| `mcp_servers/image_gen_server.py` | Branch MiniMax completa | Média |
| `src/settings.py` | Candidatos de auto-detect | Baixa |

## Ordem de Implementação

1. Provider detection (`llm_core.py`)
2. Endpoint resolver (`endpoint_resolver.py`)
3. Image gen server (`image_gen_server.py`)
4. Settings candidates (`settings.py`)
5. Testes
