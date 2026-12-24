"""Testes de contrato (wire protocol) com os SDKs REAIS OpenAI e Anthropic.

Executa ``openai.AsyncOpenAI`` e ``anthropic.AsyncAnthropic`` contra o app
FastAPI real (``server.app`` — GatewayGuard, roteadores, geradores SSE) com
apenas o ``MuseClient`` mockado (sem rede para a Meta). Valida o protocolo
da perspectiva do cliente — o que os testes unitarios nao cobrem.

Ambientes sem os SDKs (CI enxuto): ``importorskip`` pula graciosamente.

Nota: este venv usa ``httpx2`` (linha 2.x usada por openai>=3/anthropic>=2);
o pacote ``httpx`` classico nao esta instalado. Fallback mantido por seguranca.
"""

from __future__ import annotations

import asyncio
import json
import sys
import types
from collections import deque
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import server  # noqa: E402
from server import ConnPool  # noqa: E402

# host TEM que estar no ALLOWED_HOSTS do GatewayGuard (DNS rebinding);
# "testserver" (default do ASGITransport) tomaria 403.
TEST_API_KEY = "k-sdk-contract-test-987654321"
TEST_PORT = 18081
TEST_BASE = "http://127.0.0.1"

# >=400 chars: nao dispara o nudge de continuacao (gatilho: len < 250, ou
# len < 400 com regex de preambulo) na rodada pos tool_result.
FINAL_ANSWER = (
    "O produto ABC-123 custa R$ 49,90 e esta disponivel em estoque para "
    "entrega imediata. O frete para capitais sai gratis acima de R$ 99,00 "
    "e o prazo medio e de tres dias uteis. O pagamento pode ser feito via "
    "Pix com 5% de desconto ou cartao em ate 12x sem juros. Aceitamos "
    "devolucao em ate 30 dias conforme a politica da loja, com etiqueta "
    "de devolucao pre-paga enviada por e-mail assim que a solicitacao e "
    "aprovada. Precisa de mais alguma informacao sobre garantia, nota "
    "fiscal ou troca direta? O catalogo completo com fotos e ficha "
    "tecnica tambem esta disponivel no site oficial da loja online."
)


def _import_httpx():
    """httpx2 (usado por openai>=3 / anthropic>=2) com fallback pra httpx."""
    try:
        import httpx2 as hx  # type: ignore[import-not-found]
        return hx
    except ImportError:
        return pytest.importorskip("httpx", reason="httpx/httpx2 nao instalado")


class ScriptedMuseClient:
    """Stub de MuseClient: reproduz eventos programados, zero rede.

    Tem TODOS os atributos que server.py toca: _closed/_gen (continuacao),
    _reg_lock/_reg_gen/_reg_commands/_last_reg_args (registro de tools),
    ws (adocao da standby via _ws_alive).
    """

    chat_script: deque = deque()
    continue_script: deque = deque()
    recorded_chats: list = []
    recorded_continues: list = []
    recorded_registrations: list = []
    _sid_seq = 0

    def __init__(self, cookies_file, vm_id=None, origin="x", shared=None):
        self.cookies_file = cookies_file
        self.shared = shared
        self._vm_id = vm_id or "vm-contract-test"
        self._closed = False
        self._gen = 1
        self._reg_lock = asyncio.Lock()
        self._reg_gen = None
        self._reg_commands = None
        self._last_reg_args = None
        # ws "vivo" pro _ws_alive (adocao da standby no pool)
        self.ws = types.SimpleNamespace(
            state=types.SimpleNamespace(name="OPEN"))

    @classmethod
    def reset(cls) -> None:
        cls.chat_script.clear()
        cls.continue_script.clear()
        cls.recorded_chats.clear()
        cls.recorded_continues.clear()
        cls.recorded_registrations.clear()
        cls._sid_seq = 0

    async def connect(self) -> None:
        self._closed = False

    async def close(self) -> None:
        self._closed = True

    async def open_session(self) -> str:
        ScriptedMuseClient._sid_seq += 1
        return f"sid-contract-{ScriptedMuseClient._sid_seq}"

    async def _register_device_commands_impl(self, wanted, node_id=None,
                                             display_name=None):
        ScriptedMuseClient.recorded_registrations.append(
            {"wanted": wanted, "node_id": node_id,
             "display_name": display_name})
        return {"ok": True}

    async def _cancel_chat(self, session_id: str) -> None:
        return None

    async def chat(self, session_id: str, prompt: str, items=None):
        ScriptedMuseClient.recorded_chats.append(
            {"session_id": session_id, "prompt": prompt, "items": items})
        events = (
            list(ScriptedMuseClient.chat_script.popleft())
            if ScriptedMuseClient.chat_script
            else [
                {"type": "event", "event": "delta.text_append",
                 "payload": {"text": "ok"}},
                {"type": "event", "event": "delta.message_done",
                 "payload": {"status": "completed"}},
            ]
        )
        for ev in events:
            yield ev

    async def continue_turn(self, session_id: str, invoke_results: list,
                            pre_text: str = ""):
        ScriptedMuseClient.recorded_continues.append(
            {"session_id": session_id,
             "invoke_results": list(invoke_results),
             "pre_text": pre_text})
        events = (
            list(ScriptedMuseClient.continue_script.popleft())
            if ScriptedMuseClient.continue_script
            else [
                {"type": "event", "event": "delta.text_append",
                 "payload": {"text": "resultado"}},
                {"type": "event", "event": "delta.message_done",
                 "payload": {"status": "completed"}},
            ]
        )
        for ev in events:
            yield ev


def _text_events(*chunks: str) -> list[dict]:
    evs = [{"type": "event", "event": "delta.text_append",
            "payload": {"text": c}} for c in chunks]
    evs.append({"type": "event", "event": "delta.message_done",
                "payload": {"status": "completed"}})
    return evs


def _invoke_events(invoke_id: str, command_id: str, params: dict,
                   pre_text: str = "") -> list[dict]:
    evs: list[dict] = []
    if pre_text:
        evs.append({"type": "event", "event": "delta.text_append",
                    "payload": {"text": pre_text}})
    evs.append({
        "type": "event", "event": "client.invoke",
        "payload": {"invoke_id": invoke_id, "command_id": command_id,
                    "params_json": json.dumps(params, ensure_ascii=False)},
    })
    return evs


@pytest.fixture()
def gateway_env(monkeypatch, tmp_path):
    """state isolado + ConnPool com ScriptedMuseClient (MUSE_PREWARM=0)."""
    ScriptedMuseClient.reset()
    monkeypatch.setenv("MUSE_PREWARM", "0")
    monkeypatch.setattr(server, "MuseClient", ScriptedMuseClient)
    monkeypatch.setattr(server, "_load_node_ids",
                        lambda n: [f"node-{i}" for i in range(n)])
    monkeypatch.setattr(server, "SESSIONS_FILE", tmp_path / "sessions.json")

    # IMPORTANTE: mutar IN PLACE (clear/update) — app.add_middleware(
    # GatewayGuard, state=state) guardou a REFERENCIA deste objeto;
    # rebindar server.state deixaria o guard olhando pro dict antigo.
    saved_state = dict(server.state)
    server.state.clear()
    pool = ConnPool("dummy-cookies.txt", max_conns=4)
    server.state.update({
        "api_key": TEST_API_KEY,
        "port": TEST_PORT,
        "session": "auto",
        "cookies_file": "dummy-cookies.txt",
        "sessions": {},
        "pending_invokes": {},
        "command_names": {},
        "conv_locks": {},
        "pool": pool,
    })
    try:
        yield ScriptedMuseClient
    finally:
        asyncio.run(pool.close_all())
        server.state.clear()
        server.state.update(saved_state)


def _make_openai(api_key: str = TEST_API_KEY):
    openai = pytest.importorskip("openai", reason="openai SDK nao instalado")
    hx = _import_httpx()
    http_client = hx.AsyncClient(
        transport=hx.ASGITransport(app=server.app))
    client = openai.AsyncOpenAI(
        api_key=api_key,
        base_url=f"{TEST_BASE}/v1",
        http_client=http_client,
        max_retries=0,
    )
    return openai, client


def _make_anthropic(api_key: str = TEST_API_KEY):
    anthropic = pytest.importorskip(
        "anthropic", reason="anthropic SDK nao instalado")
    hx = _import_httpx()
    http_client = hx.AsyncClient(
        transport=hx.ASGITransport(app=server.app))
    client = anthropic.AsyncAnthropic(
        api_key=api_key,
        base_url=TEST_BASE,
        http_client=http_client,
        max_retries=0,
    )
    return anthropic, client


# ======================================================================
# OpenAI SDK
# ======================================================================


def test_openai_models_list(gateway_env):
    _, client = _make_openai()

    async def run():
        async with client:
            page = await client.models.list()
            ids = [m.id for m in page.data]
            assert "muse" in ids

    asyncio.run(run())


def test_openai_chat_non_streaming(gateway_env):
    gateway_env.chat_script.append(_text_events("Ola, ", "mundo!"))
    _, client = _make_openai()

    async def run():
        async with client:
            resp = await client.chat.completions.create(
                model="muse",
                messages=[{"role": "user", "content": "Diga ola"}],
            )
            assert resp.model == "muse"
            assert resp.object == "chat.completion"
            assert len(resp.choices) == 1
            choice = resp.choices[0]
            assert choice.finish_reason == "stop"
            assert choice.message.role == "assistant"
            assert choice.message.content == "Ola, mundo!"
            assert resp.usage is not None
            assert resp.usage.completion_tokens > 0
            # o prompt chegou aplanado no client mockado
            chat = gateway_env.recorded_chats[0]
            assert "Diga ola" in chat["prompt"]

    asyncio.run(run())


def test_openai_chat_streaming(gateway_env):
    gateway_env.chat_script.append(_text_events("Parte 1 ", "Parte 2", "!"))
    _, client = _make_openai()

    async def run():
        async with client:
            stream = await client.chat.completions.create(
                model="muse",
                messages=[{"role": "user", "content": "Stream de teste"}],
                stream=True,
            )
            pieces: list[str] = []
            finish_reasons: list[str] = []
            roles: list[str] = []
            async for chunk in stream:
                assert chunk.model == "muse"
                if chunk.choices:
                    c = chunk.choices[0]
                    if c.delta.role:
                        roles.append(c.delta.role)
                    if c.delta.content:
                        pieces.append(c.delta.content)
                    if c.finish_reason:
                        finish_reasons.append(c.finish_reason)
            assert "".join(pieces) == "Parte 1 Parte 2!"
            assert roles == ["assistant"]
            assert finish_reasons == ["stop"]

    asyncio.run(run())


def test_openai_tool_calls(gateway_env):
    gateway_env.chat_script.append(_invoke_events(
        invoke_id="inv-oa-1",
        command_id="get_weather",
        params={"city": "Belem", "unit": "celsius"},
    ))
    _, client = _make_openai()
    tools = [{
        "type": "function",
        "function": {
            "name": "get_weather",
            "description": "Consulta o clima de uma cidade",
            "parameters": {
                "type": "object",
                "properties": {
                    "city": {"type": "string"},
                    "unit": {"type": "string"},
                },
                "required": ["city"],
            },
        },
    }]

    async def run():
        async with client:
            resp = await client.chat.completions.create(
                model="muse",
                messages=[{"role": "user", "content": "Qual o clima em Belem?"}],
                tools=tools,
            )
            choice = resp.choices[0]
            assert choice.finish_reason == "tool_calls"
            assert choice.message.tool_calls is not None
            assert len(choice.message.tool_calls) == 1
            tc = choice.message.tool_calls[0]
            assert tc.id == "inv-oa-1"
            assert tc.type == "function"
            assert tc.function.name == "get_weather"
            assert json.loads(tc.function.arguments) == {
                "city": "Belem", "unit": "celsius"}
            # a tool foi registrada como device_command na conexao
            assert len(gateway_env.recorded_registrations) == 1

    asyncio.run(run())


# ======================================================================
# Anthropic SDK
# ======================================================================


def test_anthropic_messages_non_streaming(gateway_env):
    gateway_env.chat_script.append(_text_events("Resposta ", "Anthropic."))
    _, client = _make_anthropic()

    async def run():
        async with client:
            msg = await client.messages.create(
                model="muse",
                max_tokens=256,
                messages=[{"role": "user", "content": "Oi Anthropic"}],
            )
            assert msg.role == "assistant"
            assert msg.model == "muse"
            assert msg.stop_reason == "end_turn"
            assert len(msg.content) == 1
            assert msg.content[0].type == "text"
            assert msg.content[0].text == "Resposta Anthropic."

    asyncio.run(run())


def test_anthropic_messages_streaming(gateway_env):
    gateway_env.chat_script.append(_text_events("Alpha ", "Beta ", "Gamma"))
    _, client = _make_anthropic()

    async def run():
        async with client:
            event_types: list[str] = []
            deltas: list[str] = []
            stream = await client.messages.create(
                model="muse",
                max_tokens=256,
                messages=[{"role": "user", "content": "Stream Anthropic"}],
                stream=True,
            )
            async for ev in stream:
                event_types.append(ev.type)
                if ev.type == "content_block_delta" \
                        and ev.delta.type == "text_delta":
                    deltas.append(ev.delta.text)
            assert "".join(deltas) == "Alpha Beta Gamma"
            assert event_types[0] == "message_start"
            assert "content_block_delta" in event_types
            assert event_types[-1] == "message_stop"

    asyncio.run(run())


def test_anthropic_tool_use_round_trip(gateway_env):
    # Turno 1: Muse pede execucao da tool via client.invoke.
    gateway_env.chat_script.append(_invoke_events(
        invoke_id="inv-anth-1",
        command_id="lookup_price",
        params={"sku": "ABC-123"},
    ))
    # Turno 2: continuacao pos tool_result (texto longo => sem nudge).
    gateway_env.continue_script.append(_text_events(FINAL_ANSWER))

    _, client = _make_anthropic()
    tools = [{
        "name": "lookup_price",
        "description": "Consulta preco por SKU",
        "input_schema": {
            "type": "object",
            "properties": {"sku": {"type": "string"}},
            "required": ["sku"],
        },
    }]

    async def run():
        async with client:
            turn1 = await client.messages.create(
                model="muse",
                max_tokens=256,
                tools=tools,
                messages=[{"role": "user", "content": "Quanto custa ABC-123?"}],
            )
            assert turn1.stop_reason == "tool_use"
            tool_blocks = [b for b in turn1.content if b.type == "tool_use"]
            assert len(tool_blocks) == 1
            tb = tool_blocks[0]
            assert tb.id == "inv-anth-1"
            assert tb.name == "lookup_price"
            assert tb.input == {"sku": "ABC-123"}

            turn2 = await client.messages.create(
                model="muse",
                max_tokens=256,
                tools=tools,
                messages=[
                    {"role": "user", "content": "Quanto custa ABC-123?"},
                    {
                        "role": "assistant",
                        "content": [{
                            "type": "tool_use",
                            "id": tb.id,
                            "name": tb.name,
                            "input": tb.input,
                        }],
                    },
                    {
                        "role": "user",
                        "content": [{
                            "type": "tool_result",
                            "tool_use_id": tb.id,
                            "content": "R$ 49,90 (em estoque)",
                        }],
                    },
                ],
            )
            assert turn2.stop_reason == "end_turn"
            assert turn2.role == "assistant"
            text_blocks = [b for b in turn2.content if b.type == "text"]
            assert len(text_blocks) == 1
            assert "R$ 49,90" in text_blocks[0].text
            # a continuacao levou o result pra MESMA conexao/sessao
            cont = gateway_env.recorded_continues
            assert len(cont) == 1
            assert cont[0]["invoke_results"] == [
                ("inv-anth-1", "R$ 49,90 (em estoque)")]
            assert cont[0]["session_id"].startswith("sid-contract-")

    asyncio.run(run())


def test_anthropic_count_tokens(gateway_env):
    _, client = _make_anthropic()

    async def run():
        async with client:
            res = await client.messages.count_tokens(
                model="muse",
                system="Voce e um assistente conciso.",
                messages=[{
                    "role": "user",
                    "content": "Conte quantos tokens esta frase consome.",
                }],
            )
            assert res.input_tokens > 0

    asyncio.run(run())


# ======================================================================
# Erros (auth 401 nos dois SDKs + rota desconhecida)
# ======================================================================


def test_openai_wrong_api_key_raises_auth_error(gateway_env):
    openai, client = _make_openai(api_key="chave-errada")

    async def run():
        async with client:
            with pytest.raises(openai.AuthenticationError) as exc_info:
                await client.chat.completions.create(
                    model="muse",
                    messages=[{"role": "user", "content": "ping"}],
                )
            assert exc_info.value.status_code == 401

    asyncio.run(run())


def test_anthropic_wrong_api_key_raises_auth_error(gateway_env):
    anthropic, client = _make_anthropic(api_key="chave-errada")

    async def run():
        async with client:
            with pytest.raises(anthropic.AuthenticationError) as exc_info:
                await client.messages.create(
                    model="muse",
                    max_tokens=64,
                    messages=[{"role": "user", "content": "ping"}],
                )
            assert exc_info.value.status_code == 401

    asyncio.run(run())


def test_unknown_route_returns_404(gateway_env):
    hx = _import_httpx()

    async def run():
        async with hx.AsyncClient(
            transport=hx.ASGITransport(app=server.app),
            base_url=TEST_BASE,
            headers={"Authorization": f"Bearer {TEST_API_KEY}"},
        ) as http:
            resp = await http.get("/v1/rota-inexistente")
            assert resp.status_code == 404

    asyncio.run(run())


def test_empty_messages_rejected_openai(gateway_env):
    # adversarial 14/12: messages:[] ia pro Muse e voltava 200 com texto
    # aleatorio — nao-spec (OpenAI exige messages nao vazio)
    hx = _import_httpx()

    async def run():
        async with hx.AsyncClient(
            transport=hx.ASGITransport(app=server.app),
            base_url=TEST_BASE,
            headers={"Authorization": f"Bearer {TEST_API_KEY}"},
        ) as http:
            resp = await http.post(
                "/v1/chat/completions",
                json={"model": "muse", "messages": [], "max_tokens": 10})
            assert resp.status_code == 400
            assert "messages" in resp.json()["error"]["message"]
            # nada chegou ao Muse
            assert gateway_env.recorded_chats == []

    asyncio.run(run())


def test_empty_messages_rejected_anthropic(gateway_env):
    hx = _import_httpx()

    async def run():
        async with hx.AsyncClient(
            transport=hx.ASGITransport(app=server.app),
            base_url=TEST_BASE,
            headers={"x-api-key": TEST_API_KEY,
                     "anthropic-version": "2023-06-01"},
        ) as http:
            resp = await http.post(
                "/v1/messages",
                json={"model": "muse", "max_tokens": 10, "messages": []})
            assert resp.status_code == 400
            assert "messages" in resp.json()["error"]["message"]
            assert gateway_env.recorded_chats == []

    asyncio.run(run())
