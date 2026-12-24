"""Testes de regressão da camada de auth (GatewayGuard).

Fixes motivados pela auditoria de segurança (14/12/2026):
1. FAIL-CLOSED: sem api_key em ``state``, TODA requisição deve ser
   negada com 503. Antes, um app importado direto como ``server:app``
   (sem passar pelo startup do ``python server.py``) rodava aberto —
   o bloco ``if expected:`` simplesmente pulava a checagem.
2. Com api_key configurada, Bearer correto/x-api-key correto passam;
   ausente ou errado negam com 401; host fora do allowlist nega 403.
"""

import asyncio
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from server import GatewayGuard  # noqa: E402

KEY = "k-teste-1234567890"


def _state(api_key):
    state = {"port": 18081}
    if api_key is not None:
        state["api_key"] = api_key
    return state


def _scope(headers):
    return {"type": "http", "headers": headers}


def _invoke(state, headers):
    """Roda o guard com app de gravação e devolve (eventos, inner_atingido)."""
    events = []
    reached = []

    async def send(event):
        events.append(event)

    async def receive():
        return {"type": "http.request"}

    async def inner(scope, receive2, send2):
        reached.append(True)
        await send2({"type": "http.response.start", "status": 200})
        await send2({"type": "http.response.body", "body": b"ok"})

    guard = GatewayGuard(inner, state)
    asyncio.run(guard(_scope(headers), receive, send))
    return events, reached


def _status(events):
    for e in events:
        if e["type"] == "http.response.start":
            return e["status"]
    return None


def _hdr(name, value):
    return (name.encode(), value.encode())


def test_a_fail_closed_sem_api_key_503():
    # REGRESSÃO: antes passava TUDO se state["api_key"] estivesse vazio.
    events, reached = _invoke(_state(None), [_hdr("host", "127.0.0.1:18081")])
    assert reached == []
    assert _status(events) == 503


def test_b_fail_closed_api_key_vazia_503():
    events, reached = _invoke(_state(""), [
        _hdr("host", "127.0.0.1:18081"),
        _hdr("authorization", "Bearer qualquer-coisa"),
    ])
    assert reached == []
    assert _status(events) == 503


def test_c_sem_auth_401():
    events, reached = _invoke(_state(KEY), [_hdr("host", "127.0.0.1:18081")])
    assert reached == []
    assert _status(events) == 401


def test_d_bearer_errado_401():
    events, reached = _invoke(_state(KEY), [
        _hdr("host", "127.0.0.1:18081"),
        _hdr("authorization", "Bearer chave-errada"),
    ])
    assert reached == []
    assert _status(events) == 401


def test_e_bearer_correto_passa():
    events, reached = _invoke(_state(KEY), [
        _hdr("host", "127.0.0.1:18081"),
        _hdr("authorization", f"Bearer {KEY}"),
    ])
    assert reached == [True]
    assert _status(events) == 200


def test_f_x_api_key_correto_passa():
    events, reached = _invoke(_state(KEY), [
        _hdr("host", "127.0.0.1:18081"),
        _hdr("x-api-key", KEY),
    ])
    assert reached == [True]
    assert _status(events) == 200


def test_g_host_fora_do_allowlist_403():
    # regressão do comportamento existente (DNS rebinding)
    events, reached = _invoke(_state(KEY), [
        _hdr("host", "evil.example:18081"),
        _hdr("authorization", f"Bearer {KEY}"),
    ])
    assert reached == []
    assert _status(events) == 403
