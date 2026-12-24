"""Testes do bridge /v1/responses (spec v2, secao 6).

Padrao real do repo: funcoes puras + generator de stream com
run_chat_round fake monkeypatchado (test_keepalive.py:187-194).
"""

import asyncio
import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import server  # noqa: E402
from muse import responses_bridge as rb  # noqa: E402
from muse.response_store import ResponseStore  # noqa: E402


@pytest.fixture(autouse=True)
def _store_limpo(tmp_path):
    # store persistente (16/12): injeta DB temporario — reset no store
    # padrao apagaria os previous_response_id reais do gateway rodando
    store = ResponseStore(tmp_path / "responses_store.db")
    old = rb._set_store(store)
    yield store
    rb._set_store(old)
    store.close()


def _conv(body):
    chat = rb.responses_request_to_openai(body)
    return chat, chat.pop("_responses_meta")


def test_input_string_e_instructions():
    chat, meta = _conv({"model": "gpt-x", "instructions": "seja breve",
                        "input": "ola"})
    assert chat["messages"] == [
        {"role": "system", "content": "seja breve"},
        {"role": "user", "content": "ola"}]
    assert meta["model"] == "gpt-x"


def test_input_array_todos_os_items():
    chat, _ = _conv({"input": [
        {"type": "message", "role": "developer",
         "content": [{"type": "input_text", "text": "dev"}]},
        {"type": "message", "role": "user", "content": "oi"},
        {"type": "reasoning", "encrypted_content": "zzz"},
        {"type": "message", "role": "assistant",
         "content": [{"type": "output_text", "text": "resposta"}]},
        {"type": "function_call", "call_id": "call_1", "name": "read",
         "arguments": '{"path": "a.txt"}'},
        {"type": "function_call_output", "call_id": "call_1",
         "output": "conteudo"},
        {"type": "web_search_call", "id": "ws_1"},
        {"type": "desconhecido"}, "nao-dict"]})
    assert chat["messages"] == [
        {"role": "system", "content": "dev"},
        {"role": "user", "content": "oi"},
        {"role": "assistant", "content": "resposta"},
        {"role": "assistant", "content": None, "tool_calls": [{
            "id": "call_1", "type": "function",
            "function": {"name": "read",
                         "arguments": '{"path": "a.txt"}'}}]},
        {"role": "tool", "tool_call_id": "call_1",
         "content": "conteudo"}]


def test_custom_tool_call_ida_e_volta():
    chat, meta = _conv({
        "input": [
            {"type": "message", "role": "user", "content": "aplica"},
            {"type": "custom_tool_call", "call_id": "call_9",
             "name": "apply_patch", "input": "*** Begin Patch"},
            {"type": "custom_tool_call_output", "call_id": "call_9",
             "output": "ok"}],
        "tools": [{"type": "custom", "name": "apply_patch",
                   "description": "patch"}]})
    args = chat["messages"][1]["tool_calls"][0]["function"]["arguments"]
    assert json.loads(args) == {"input": "*** Begin Patch"}
    assert chat["messages"][2] == {"role": "tool",
                                   "tool_call_id": "call_9",
                                   "content": "ok"}
    resp = rb.norm_output_to_response(
        "", [{"id": "call_10", "name": "apply_patch",
              "arguments": {"input": "*** Begin Patch 2"}}], meta)
    item = resp["output"][0]
    assert item["type"] == "custom_tool_call"
    assert item["input"] == "*** Begin Patch 2"
    assert item["call_id"] == "call_10"


def test_function_call_output_lista_normalizada():
    chat, _ = _conv({"input": [
        {"type": "message", "role": "user", "content": "vai"},
        {"type": "function_call_output", "call_id": "c1",
         "output": [{"type": "input_text", "text": "linha1"},
                    {"type": "input_text", "text": "linha2"}]},
        {"type": "function_call_output", "call_id": "c2",
         "output": {"output": "aninhado"}},
        {"type": "function_call_output", "call_id": "c3",
         "output": 42}]})
    contents = [m["content"] for m in chat["messages"]
                if m["role"] == "tool"]
    assert contents == ["linha1linha2", "aninhado", "42"]


def test_imagem_vira_text_mais_image_url():
    chat, _ = _conv({"input": [{"type": "message", "role": "user",
                                "content": [
        {"type": "input_text", "text": "veja"},
        {"type": "input_image",
         "image_url": "data:image/png;base64,iVBORw0KGgo="},
        {"type": "input_file", "filename": "doc.pdf"}]}]})
    assert chat["messages"][0]["content"] == [
        {"type": "text", "text": "veja"},
        {"type": "image_url",
         "image_url": {"url": "data:image/png;base64,iVBORw0KGgo="}},
        {"type": "text", "text": "[file attached: doc.pdf]"}]

def test_tools_flat_e_custom_viram_wrapper():
    chat, meta = _conv({"input": "oi", "tools": [
        {"type": "function", "name": "read", "description": "le",
         "parameters": {"type": "object",
                        "properties": {"path": {"type": "string"}},
                        "required": ["path"]}, "strict": True},
        {"type": "custom", "name": "apply_patch",
         "description": "patch"},
        {"type": "web_search", "name": "busca"},
        {"type": "function"}, "lixo",
        {"type": "function", "name": "quebrada",
         "parameters": {"properties": ["path"]}},
        {"type": "function", "name": "quebrada2",
         "parameters": {"properties": {}, "required": "path"}}]})
    assert [t["function"]["name"] for t in chat["tools"]] == \
        ["read", "apply_patch"]
    custom = chat["tools"][1]["function"]
    assert custom["parameters"]["required"] == ["input"]
    assert custom["parameters"]["properties"]["input"]["type"] == "string"
    assert [t["type"] for t in meta["tools"]] == ["function", "custom"]
    assert meta["custom_tools"] == {"apply_patch"}


def test_tool_choice_shapes():
    chat, meta = _conv({"input": "oi", "tool_choice": "required"})
    assert chat["tool_choice"] == meta["tool_choice"] == "required"
    chat, meta = _conv({"input": "oi", "tool_choice":
                        {"type": "function", "name": "read"}})
    assert chat["tool_choice"] == {"type": "function",
                                   "function": {"name": "read"}}
    assert meta["tool_choice"] == {"type": "function", "name": "read"}
    chat, meta = _conv({"input": "oi", "tool_choice":
                        {"type": "custom", "name": "apply_patch"}})
    assert chat["tool_choice"]["function"]["name"] == "apply_patch"
    assert meta["tool_choice"] == {"type": "custom",
                                   "name": "apply_patch"}
    chat, meta = _conv({"input": "oi", "tool_choice": {
        "type": "allowed_tools", "mode": "required",
        "tools": [{"type": "function", "name": "read"}]}})
    assert chat["tool_choice"] == {
        "type": "allowed_tools",
        "allowed_tools": {"mode": "required", "tools": [
            {"type": "function", "function": {"name": "read"}}]}}
    assert meta["tool_choice"]["mode"] == "required"


def test_prompt_cache_key_vira_user_sintetico():
    chat, _ = _conv({"input": "oi", "prompt_cache_key": "conv-123"})
    assert chat["user"] == "conv-123"
    chat, _ = _conv({"input": "oi", "user": "andrey",
                     "prompt_cache_key": "conv-123"})
    assert chat["user"] == "andrey"


def test_metadata_user_id_repassado():
    chat, _ = _conv({"input": "oi",
                     "metadata": {"user_id": "u-1", "outro": "x"}})
    assert chat["metadata"] == {"user_id": "u-1", "outro": "x"}
    chat, _ = _conv({"input": "oi", "prompt_cache_key": "conv-1",
                     "metadata": {"user_id": "u-1"}})
    assert chat["user"] == "conv-1"
    assert "user_id" not in chat.get("metadata", {})


def test_validacao_400():
    casos = ["nao-dict", {"background": True, "input": "oi"},
             {"instructions": 42, "input": "oi"}, {"input": 42}, {},
             {"input": ""}, {"instructions": "sys", "input": []},
             {"input": [{"type": "message", "role": "system",
                         "content": "so system"}]},
             {"input": "oi", "tool_choice": "talvez"},
             {"input": "oi", "tool_choice": {"type": "function"}},
             {"input": [{"type": "item_reference", "id": "x"},
                        {"type": "message", "role": "user",
                         "content": "oi"}]},
             {"input": [{"type": "message", "role": "user",
                         "content": [{"type": "input_image",
                                      "file_id": "file-1"}]}]}]
    for body in casos:
        with pytest.raises(ValueError):
            rb.responses_request_to_openai(body)


def test_duas_convs_sem_user_users_distintos():
    chat1, _ = _conv({"instructions": "sys", "input": "mesma"})
    chat2, _ = _conv({"instructions": "sys", "input": "mesma"})
    assert chat1["user"].startswith("resp-")
    assert chat1["user"] != chat2["user"]
    assert server.compute_conv_key(chat1, "openai") != \
        server.compute_conv_key(chat2, "openai")


def test_response_campos_echo_e_usage_nao_zero():
    _, meta = _conv({"model": "gpt-x", "input": "ola mundo",
                     "tools": [{"type": "function", "name": "read",
                                "description": "le",
                                "parameters": {"type": "object",
                                               "properties": {}}}],
                     "tool_choice": "auto"})
    meta["input_tokens"] = 123
    resp = rb.norm_output_to_response("resposta final", None, meta)
    assert resp["object"] == "response"
    assert resp["status"] == "completed" and resp["model"] == "gpt-x"
    assert resp["store"] is False and resp["tool_choice"] == "auto"
    assert resp["tools"][0]["name"] == "read"
    assert resp["output"][0]["content"][0]["text"] == "resposta final"
    assert resp["output_text"] == "resposta final"
    assert resp["usage"]["input_tokens"] == 123
    assert resp["usage"]["output_tokens"] >= 1
    assert resp["usage"]["total_tokens"] == \
        123 + resp["usage"]["output_tokens"]


def test_response_multiplos_function_calls():
    _, meta = _conv({"input": "oi"})
    calls = [{"id": "call_1", "name": "read",
              "arguments": {"path": "a"}},
             {"id": "call_2", "name": "shell",
              "arguments": {"command": "dir"}},
             {"name": "sem_id", "arguments": {}}]
    resp = rb.norm_output_to_response("", calls, meta)
    assert [i["type"] for i in resp["output"]] == ["function_call"] * 3
    assert resp["output"][0]["call_id"] == "call_1"
    assert json.loads(resp["output"][1]["arguments"]) == {"command": "dir"}
    assert resp["output"][2]["call_id"].startswith("call_")
    assert resp["usage"]["output_tokens"] >= 1


def test_response_texto_mais_calls():
    _, meta = _conv({"input": "oi"})
    resp = rb.norm_output_to_response(
        "vou ler", [{"id": "c1", "name": "read", "arguments": {}}], meta)
    assert [i["type"] for i in resp["output"]] == \
        ["message", "function_call"]

def _parse_sse(chunks):
    events = []
    for chunk in chunks:
        if chunk.startswith(":"):
            events.append(("ping", None))
            continue
        lines = chunk.strip().split("\n")
        data = json.loads(lines[1][len("data: "):])
        assert data["type"] == lines[0][len("event: "):]
        events.append((data["type"], data))
    return events


def _run_stream(monkeypatch, fake_round, body=None):
    monkeypatch.setattr(server, "run_chat_round", fake_round)
    chat, meta = _conv(body or {"input": "oi", "stream": True})
    meta["input_tokens"] = 50

    async def collect():
        return [x async for x in server._resp_stream(None, chat, meta)]

    chunks = asyncio.run(collect())
    return chunks, _parse_sse(chunks), meta


def test_stream_ordem_eventos_e_done_igual_deltas(monkeypatch):
    async def fake_round(request, body, protocol, result):
        yield ("ping", None)
        yield ("text", "ola ")
        yield ("text", "mundo")
        result["text"] = "DIVERGENTE do streamado"
        result["calls"] = None

    _, events, _ = _run_stream(monkeypatch, fake_round)
    assert [t for t, _ in events] == [
        "response.created", "response.in_progress", "ping",
        "response.output_item.added", "response.content_part.added",
        "response.output_text.delta", "response.output_text.delta",
        "response.output_text.done", "response.content_part.done",
        "response.output_item.done", "response.completed"]
    deltas = "".join(d["delta"] for t, d in events
                     if t == "response.output_text.delta")
    done = next(d for t, d in events if t == "response.output_text.done")
    assert done["text"] == deltas == "ola mundo"
    completed = events[-1][1]["response"]
    assert completed["output"][0]["content"][0]["text"] == "ola mundo"
    assert completed["usage"]["input_tokens"] == 50
    assert completed["usage"]["total_tokens"] > 50
    item_ids = {d["item_id"] for _, d in events if d and "item_id" in d}
    assert len(item_ids) == 1
    seqs = [d["sequence_number"] for _, d in events if d]
    assert seqs == sorted(seqs) and len(set(seqs)) == len(seqs)


def test_stream_sem_done_e_function_call(monkeypatch):
    async def fake_round(request, body, protocol, result):
        yield ("text", "vou ler")
        result["text"] = "vou ler"
        result["calls"] = [{"id": "call_1", "name": "read",
                            "arguments": {"path": "a.txt"}}]

    chunks, events, _ = _run_stream(monkeypatch, fake_round)
    assert not any("[DONE]" in c for c in chunks)
    types = [t for t, _ in events]
    assert "response.function_call_arguments.delta" in types
    assert "response.function_call_arguments.done" in types
    completed = events[-1][1]["response"]
    assert [i["type"] for i in completed["output"]] == \
        ["message", "function_call"]
    assert completed["output"][1]["call_id"] == "call_1"
    assert json.loads(completed["output"][1]["arguments"]) == \
        {"path": "a.txt"}


def test_stream_erro_vira_response_failed(monkeypatch):
    async def fake_round(request, body, protocol, result):
        yield ("text", "parcial")
        raise RuntimeError("backend caiu")

    _, events, meta = _run_stream(monkeypatch, fake_round)
    assert events[-1][0] == "response.failed"
    assert events[-1][1]["response"]["status"] == "failed"
    assert "backend caiu" in \
        events[-1][1]["response"]["error"]["message"]
    assert meta.get("failed") is True


def test_stream_vazio_completed_texto_vazio(monkeypatch):
    async def fake_round(request, body, protocol, result):
        result["text"] = ""
        result["calls"] = None
        if False:
            yield

    _, events, _ = _run_stream(monkeypatch, fake_round)
    assert events[-1][0] == "response.completed"
    assert events[-1][1]["response"]["output"][0]["content"][0]["text"] == ""


def test_prev_id_merge_incremental():
    rb.remember_response("resp_antigo", [
        {"role": "system", "content": "sys"},
        {"role": "user", "content": "primeira"},
        {"role": "assistant", "content": "resposta"}])
    chat, _ = _conv({"instructions": "sys",
                     "previous_response_id": "resp_antigo",
                     "input": [{"type": "message", "role": "user",
                                "content": "segunda"}]})
    assert chat["messages"] == [
        {"role": "system", "content": "sys"},
        {"role": "user", "content": "primeira"},
        {"role": "assistant", "content": "resposta"},
        {"role": "user", "content": "segunda"}]


def test_prev_id_ignorado_com_history():
    chat, _ = _conv({"previous_response_id": "resp_inexistente",
                     "input": [
                         {"type": "message", "role": "user",
                          "content": "oi"},
                         {"type": "message", "role": "assistant",
                          "content": "ola"},
                         {"type": "message", "role": "user",
                          "content": "de novo"}]})
    assert len(chat["messages"]) == 3


def test_prev_id_desconhecido_sem_history_400():
    with pytest.raises(ValueError, match="history completo"):
        rb.responses_request_to_openai(
            {"previous_response_id": "resp_nada", "input": "oi"})


def test_prev_store_teto_fifo(_store_limpo):
    for i in range(rb._PREV_MAX_ENTRIES + 5):
        rb.remember_response(f"resp_{i}",
                             [{"role": "user", "content": "x"}])
    assert len(_store_limpo) == rb._PREV_MAX_ENTRIES
    assert rb._lookup_response("resp_0") is None
    assert rb._lookup_response(
        f"resp_{rb._PREV_MAX_ENTRIES + 4}") is not None


def test_prev_store_teto_bytes_e_ttl(_store_limpo):
    grande = "x" * (rb._PREV_MAX_BYTES // 2)
    for rid in ("resp_a", "resp_b", "resp_c"):
        rb.remember_response(rid, [{"role": "user",
                                    "content": grande}])
    assert _store_limpo.total_bytes() <= rb._PREV_MAX_BYTES
    assert rb._lookup_response("resp_a") is None
    # envelhece resp_c alem do TTL direto no DB (antes: mutava o dict)
    import time as _time
    _store_limpo._conn.execute(
        "UPDATE responses SET ts = ? WHERE response_id = 'resp_c'",
        (_time.time() - rb._PREV_TTL_S - 1,))
    _store_limpo._conn.commit()
    assert rb._lookup_response("resp_c") is None


def test_rota_registrada():
    rotas = {(r.path, tuple(sorted(r.methods or [])))
             for r in server.app.routes}
    assert ("/v1/responses", ("POST",)) in rotas


def test_guard_bloqueia_responses_sem_auth():
    events, reached = [], []

    async def send(event):
        events.append(event)

    async def receive():
        return {"type": "http.request"}

    async def inner(scope, receive2, send2):
        reached.append(True)

    guard = server.GatewayGuard(inner,
                                {"port": 18081, "api_key": "k-teste"})
    scope = {"type": "http", "path": "/v1/responses",
             "headers": [(b"host", b"127.0.0.1:18081")]}
    asyncio.run(guard(scope, receive, send))
    assert reached == [] and events[0]["status"] == 401
