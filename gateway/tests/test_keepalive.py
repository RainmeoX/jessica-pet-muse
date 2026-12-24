"""Testes A-E (15/12/2026): keepalive de cookies, SSE keepalive,
fail-fast do pool, _drop em sessao invalida e retry do chat.stream.

Tudo com mocks — nenhuma rede real.
"""

import asyncio
import json
import sys
import time
from contextlib import asynccontextmanager
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import server  # noqa: E402
from muse.client import MuseClient, MuseError, load_cookies  # noqa: E402
from muse.transport import Response  # noqa: E402
from server import ConnPool, PoolBusyError, PoolEntry  # noqa: E402


# ---------- fakes ----------

class FakeResp:
    def __init__(self, status, cookies=None):
        self.status_code = status
        self.cookies = cookies or {}


class FakeHTTP:
    def __init__(self, resp):
        self.resp = resp
        self.headers = {}
        self.cookies = {}
        self.urls = []

    def get(self, url, timeout=None):
        self.urls.append(url)
        return self.resp


class FakePoolClient:
    def __init__(self, cookies_file="x", vm_id=None, origin="x", shared=None):
        self.closed = False
        self.dedicated = False
        self.ws = None
        self._vm_id = "vm-1"
        self._closed = False
        self._gen = 0

    async def connect(self, force_new_token=False):
        pass

    async def close(self):
        self.closed = True
        self._closed = True

    async def request(self, method, path, timeout=None):
        return 200, b"{}"


def make_pool(monkeypatch, tmp_path, max_conns=2):
    monkeypatch.setattr(server, "MuseClient", FakePoolClient)
    monkeypatch.setattr(server, "_load_node_ids",
                        lambda n: [f"node-{i}" for i in range(n)])
    monkeypatch.setattr(server, "SESSIONS_FILE", tmp_path / "sessions.json")
    monkeypatch.setitem(server.state, "sessions", {})
    return ConnPool("dummy-cookies.txt", max_conns=max_conns)


def write_cookie_file(path):
    path.write_text(
        "# Netscape HTTP Cookie File\n"
        ".muse.ai\tTRUE\t/\tTRUE\t0\tsess\tOLD\n"
        ".muse.ai\tTRUE\t/\tTRUE\t0\tother\tKEEP\n",
        encoding="utf-8")


# ---------- A. keepalive de cookies ----------

def test_keepalive_rotaciona_merge_e_grava_atomico(tmp_path):
    f = tmp_path / "cookies.txt"
    write_cookie_file(f)
    client = MuseClient(str(f))
    client._http = FakeHTTP(FakeResp(200, {"sess": "NEW", "fresh": "X"}))
    status, changed = client.renew_session_cookies()
    assert (status, changed) == (200, True)
    assert client._http.urls == ["https://muse.ai/api/session"]
    cookies = load_cookies(str(f))
    assert cookies["sess"] == "NEW"
    assert cookies["other"] == "KEEP"
    assert cookies["fresh"] == "X"
    assert client._cookies["sess"] == "NEW"
    text = f.read_text(encoding="utf-8")
    assert text.startswith("# Netscape")
    assert list(tmp_path.glob("*.tmp")) == []


def test_keepalive_sem_mudanca_nao_regrava(tmp_path):
    f = tmp_path / "cookies.txt"
    write_cookie_file(f)
    before = f.read_bytes()
    client = MuseClient(str(f))
    client._http = FakeHTTP(FakeResp(200, {"sess": "OLD"}))
    assert client.renew_session_cookies() == (200, False)
    assert f.read_bytes() == before


def test_keepalive_401_nao_crasha_e_conta_falha(tmp_path, capsys,
                                                monkeypatch):
    f = tmp_path / "cookies.txt"
    write_cookie_file(f)
    before = f.read_bytes()
    client = MuseClient(str(f))
    client._http = FakeHTTP(FakeResp(401))
    assert client.renew_session_cookies() == (401, False)
    assert f.read_bytes() == before
    monkeypatch.setitem(server._KEEPALIVE, "renovacoes", 0)
    monkeypatch.setitem(server._KEEPALIVE, "falhas", 0)
    monkeypatch.setitem(server._KEEPALIVE, "ultimo_ts", None)
    ok = asyncio.run(server._keepalive_once(client))
    assert ok is False
    assert server._KEEPALIVE["falhas"] == 1
    assert server._KEEPALIVE["renovacoes"] == 0
    assert server._KEEPALIVE["ultimo_ts"] is not None
    assert "[keepalive] sessao rejeitada (HTTP 401)" in capsys.readouterr().out


def test_keepalive_loop_zero_desabilita():
    asyncio.run(asyncio.wait_for(server._keepalive_loop(0), timeout=1))
    assert server._env_seconds("MUSE_KEEPALIVE_S_INEXISTENTE_X", 600) == 600


def test_healthz_expoe_keepalive(monkeypatch, tmp_path):
    make_pool(monkeypatch, tmp_path)
    entry = PoolEntry("__control__", FakePoolClient(), None, None,
                      sticky=True)

    class FakePool:
        def stats(self):
            return {"entries": 1}

        @asynccontextmanager
        async def acquire(self, key):
            yield entry

    monkeypatch.setitem(server.state, "pool", FakePool())
    monkeypatch.setitem(server.state, "session", "auto")
    out = asyncio.run(server.healthz())
    assert out["ok"] is True
    assert set(out["keepalive"]) == {"renovacoes", "falhas", "ultimo_ts"}


# ---------- B. SSE keepalive ----------

class FakeRequest:
    async def is_disconnected(self):
        return False


def test_sse_keepalive_so_antes_do_primeiro_token(monkeypatch):
    monkeypatch.setenv("MUSE_SSE_KEEPALIVE_S", "0.03")

    class SlowClient:
        async def chat(self, session_id, prompt, items=None):
            await asyncio.sleep(0.12)
            yield {"type": "event", "event": "delta.text_append",
                   "payload": {"session_id": session_id, "text": "oi"}}
            await asyncio.sleep(0.12)
            yield {"type": "event", "event": "delta.message_done",
                   "payload": {"session_id": session_id,
                               "status": "completed"}}

    async def collect():
        return [item async for item in server.chat_events(
            FakeRequest(), SlowClient(), "ola", session_id="sid-123456")]

    items = asyncio.run(collect())
    kinds = [k for k, _ in items]
    first_event = kinds.index("event")
    assert "ping" in kinds[:first_event]
    assert "ping" not in kinds[first_event:]


def test_sse_keepalive_comentario_openai_e_anthropic(monkeypatch):
    async def fake_round(request, body, protocol, result):
        yield ("ping", None)
        yield ("text", "oi")
        result["text"] = "oi"
        result["calls"] = None

    monkeypatch.setattr(server, "run_chat_round", fake_round)

    async def collect(gen):
        return [x async for x in gen]

    oa = asyncio.run(collect(server._oa_stream(None, {}, "muse", False)))
    assert oa[0] == ": keepalive\n\n"
    assert "assistant" in oa[1]
    anth = asyncio.run(collect(
        server._anth_stream(None, {}, "muse", "msg_1")))
    assert anth[0] == ": keepalive\n\n"
    assert "message_start" in anth[1]


# ---------- C. fail-fast do pool ----------

def _saturate(pool, age_s):
    pool._free_slots = []
    for i in range(pool.max_conns):
        e = PoolEntry(f"conv:c{i}", FakePoolClient(), f"node-{i}", i)
        e.in_flight = 1
        e.last_used = time.monotonic() - age_s
        pool.entries[e.key] = e


def test_pool_fail_fast_429_com_motivo(monkeypatch, tmp_path):
    pool = make_pool(monkeypatch, tmp_path, max_conns=2)
    _saturate(pool, age_s=pool.SATURATED_WAIT_S + 60)

    async def attempt():
        async with pool.acquire("conv:nova"):
            pass

    t0 = time.monotonic()
    with pytest.raises(PoolBusyError, match=r"pool ocupado \(2/2") as ei:
        asyncio.run(attempt())
    assert time.monotonic() - t0 < 2
    assert ei.value.status == 429
    assert "conexoes em uso" in str(ei.value)


def test_pool_burst_recente_espera_antes_do_429(monkeypatch, tmp_path):
    pool = make_pool(monkeypatch, tmp_path, max_conns=2)
    pool.SATURATED_WAIT_S = 0.25
    _saturate(pool, age_s=0)

    async def attempt():
        async with pool.acquire("conv:nova"):
            pass

    t0 = time.monotonic()
    with pytest.raises(PoolBusyError):
        asyncio.run(attempt())
    assert time.monotonic() - t0 >= 0.2


# ---------- D. _drop em sessao invalida ----------

def _entry_no_pool(pool, key="conv:abc"):
    e = PoolEntry(key, FakePoolClient(), "node-0", 0)
    pool.entries[key] = e
    pool._free_slots = [1]
    server.state["sessions"]["abc"] = {"sid": "sid-velho",
                                       "created_at": 0, "last_used": 0}
    return e


def test_drop_em_chat_stream_status_invalido(monkeypatch, tmp_path):
    pool = make_pool(monkeypatch, tmp_path)
    entry = _entry_no_pool(pool)

    async def attempt():
        async with pool.acquire("conv:abc",
                                drop_on_session_error=True):
            raise MuseError("chat.stream: 500 b'err'", status=500,
                            kind="chat_stream")

    with pytest.raises(MuseError):
        asyncio.run(attempt())
    assert "conv:abc" not in pool.entries
    assert entry.client.closed is True
    assert "abc" not in server.state["sessions"]
    assert 0 in pool._free_slots


def test_drop_em_falha_de_auth(monkeypatch, tmp_path):
    pool = make_pool(monkeypatch, tmp_path)
    _entry_no_pool(pool)

    async def attempt():
        async with pool.acquire("conv:abc",
                                drop_on_session_error=True):
            raise MuseError("API /api/session falhou: 401: x",
                            status=401, kind="api")

    with pytest.raises(MuseError):
        asyncio.run(attempt())
    assert "conv:abc" not in pool.entries
    assert "abc" not in server.state["sessions"]


def test_erro_generico_nao_dropa(monkeypatch, tmp_path):
    pool = make_pool(monkeypatch, tmp_path)
    entry = _entry_no_pool(pool)

    async def attempt():
        async with pool.acquire("conv:abc",
                                drop_on_session_error=True):
            raise MuseError("boom generico")

    with pytest.raises(MuseError):
        asyncio.run(attempt())
    assert pool.entries["conv:abc"] is entry
    assert "abc" in server.state["sessions"]
    assert entry.in_flight == 0


# ---------- E. retry do chat.stream ----------

class ChatHarness:
    """MuseClient com transporte roteirizado, sem rede/WS."""

    def __init__(self, scripts):
        self.scripts = list(scripts)
        self.sends = 0
        self.connects = []
        self.disconnects = 0
        self.waiter = None
        client = MuseClient("dummy-cookies.txt")
        self.client = client

        async def _noop(*a, **kw):
            return None

        async def _connect(force_new_token=False):
            self.connects.append(force_new_token)

        async def _disconnect(gen=None):
            self.disconnects += 1
            return True

        async def _send(method, path, body):
            self.sends += 1
            sid = self.sends
            for make in self.scripts.pop(0):
                self.waiter.queue.put_nowait(make(sid))
            return sid

        def _register(pred):
            self.waiter = type("W", (), {"queue": asyncio.Queue()})()
            return self.waiter

        client._connect_restored = _noop
        client.subscribe = _noop
        client._after_reconnect = _noop
        client._cancel_chat = _noop
        client.connect = _connect
        client._disconnect = _disconnect
        client._send = _send
        client._register = _register
        client._unregister = lambda w: None

    async def collect(self):
        return [ev async for ev in self.client.chat("sid-123456", "ola")]


def _resp(status):
    return lambda sid: Response(kind="response", stream_id=sid,
                                status=status, body=b"err")


def _chunk(*events):
    body = b"".join(
        (json.dumps({"type": "event", "event": name,
                     "payload": payload}) + "\n").encode()
        for name, payload in events)
    return lambda sid: Response(kind="body_chunk", stream_id=sid, body=body)


_TEXT = ("delta.text_append", {"session_id": "sid-123456", "text": "oi"})
_DONE = ("delta.message_done",
         {"session_id": "sid-123456", "status": "completed"})


def test_chat_stream_retry_sem_emissao():
    h = ChatHarness([
        [_resp(500)],
        [_resp(200), _chunk(_TEXT, _DONE)],
    ])
    events = asyncio.run(h.collect())
    texts = [e["payload"]["text"] for e in events
             if e.get("event") == "delta.text_append"]
    assert texts == ["oi"]
    assert h.sends == 2
    assert h.connects == [True]
    assert h.disconnects == 1


def test_chat_stream_sem_retry_apos_emissao():
    h = ChatHarness([
        [_resp(200), _chunk(_TEXT), _resp(500)],
    ])
    got = []

    async def collect():
        async for ev in h.client.chat("sid-123456", "ola"):
            got.append(ev)

    with pytest.raises(MuseError) as ei:
        asyncio.run(collect())
    assert ei.value.status == 500
    assert ei.value.kind == "chat_stream"
    assert [e.get("event") for e in got] == ["delta.text_append"]
    assert h.sends == 1
    assert h.connects == []


def test_chat_stream_retry_esgota_3_tentativas():
    h = ChatHarness([[_resp(503)], [_resp(503)], [_resp(503)]])
    with pytest.raises(MuseError) as ei:
        asyncio.run(h.collect())
    assert ei.value.status == 503
    assert h.sends == 3
    assert h.connects == [True, True]
