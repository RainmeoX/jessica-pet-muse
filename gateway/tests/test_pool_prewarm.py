"""Testes de regressao das otimizacoes de latencia (14/12/2026).

Cobre:
1. ToolCallFilter: resposta comecando com fence ``` passa no 1o chunk
   (antes: hold de ate 160 chars atrasava o TTFT de respostas-codigo).
2. ConnPool.prewarm(): N conexoes standby (MUSE_PREWARM_N, default 2)
   com sessao vazia pre-materializada, adotadas pelas primeiras
   conversas conv:* (sem TLS/Noise/open_session novo). N=2 existe
   porque o OpenCode dispara geracao de titulo (sem tools) e o
   request principal quase juntos — 1 standby so deixava a conversa
   principal nascendo fria (dogfood 14/12).
3. ConnPool._close_idle(): standby NAO e vitima do sweeper idle.
4. Cache compartilhado de token: 2a conexao com cache fresco nao
   refaz discover_vm/hatch (guardadas em shared_token do pool).
"""

import asyncio
import json
import os
import sys
import time
import types
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import server  # noqa: E402
from server import ToolCallFilter, ConnPool, PoolEntry  # noqa: E402


# ---------- stubs ----------


class FakeClient:
    """MuseClient de mentira: connect()/open_session() sao no-op, sem rede."""

    instances: list["FakeClient"] = []
    _sid_n = 0  # contador de classe: sids unicos entre instancias
    open_delay = 0.0  # class attr: nova instancia herda delay de teste

    def __init__(self, cookies_file, vm_id=None, origin="x", shared=None):
        self.cookies_file = cookies_file
        self.shared = shared
        self.connect_calls = 0
        self.open_calls = 0
        self.closed = False
        self.dedicated = False
        # estado de subscription espelhando MuseClient (roteamento invokes)
        self._subscribed: set[str] = set()
        self._stream_to_session: dict[int, str] = {}
        # ws "vivo" pro _ws_alive (state.name == "OPEN")
        self.ws = types.SimpleNamespace(
            state=types.SimpleNamespace(name="OPEN"))
        FakeClient.instances.append(self)

    async def connect(self):
        self.connect_calls += 1

    async def open_session(self):
        self.open_calls += 1
        if self.open_delay:
            await asyncio.sleep(self.open_delay)
        FakeClient._sid_n += 1
        sid = f"sid-{FakeClient._sid_n}"
        self._subscribed.add(sid)
        self._stream_to_session[10 + FakeClient._sid_n] = sid
        return sid

    def forget_session(self, sid):
        self._subscribed.discard(sid)
        for k in [k for k, v in self._stream_to_session.items()
                  if v == sid]:
            self._stream_to_session.pop(k, None)

    async def close(self):
        self.closed = True


def standby_key(pool: ConnPool) -> str | None:
    """Primeira key __standby:N__ presente no pool (ou None)."""
    for k in pool.entries:
        if k.startswith(pool.STANDBY_PREFIX):
            return k
    return None


def standby_entry(pool: ConnPool) -> PoolEntry | None:
    k = standby_key(pool)
    return pool.entries[k] if k else None


def make_pool(monkeypatch, tmp_path, max_conns=2, prewarm_n="1") -> ConnPool:
    monkeypatch.setattr(server, "MuseClient", FakeClient)
    monkeypatch.setattr(server, "_load_node_ids",
                        lambda n: [f"node-{i}" for i in range(n)])
    # isolamento: sessions.json e sessions_map em area temporaria do teste
    monkeypatch.setattr(server, "SESSIONS_FILE", tmp_path / "sessions.json")
    monkeypatch.setitem(server.state, "sessions", {})
    monkeypatch.setenv("MUSE_PREWARM_N", prewarm_n)
    FakeClient.instances.clear()
    FakeClient._sid_n = 0
    return ConnPool("dummy-cookies.txt", max_conns=max_conns)


@pytest.fixture()
def pool(monkeypatch, tmp_path):
    return make_pool(monkeypatch, tmp_path, max_conns=2, prewarm_n="1")


@pytest.fixture()
def pool_n2(monkeypatch, tmp_path):
    return make_pool(monkeypatch, tmp_path, max_conns=4, prewarm_n="2")


# ---------- 1. ToolCallFilter fence ----------


def test_fence_prefix_passa_no_primeiro_chunk():
    flt = ToolCallFilter()
    out = flt.feed("```python\nprint(1)\n```")
    assert out == "```python\nprint(1)\n```"
    assert flt.mode == "pass"
    assert flt.feed("mais") == "mais"


def test_fence_hold_nao_mais_existe_nem_no_limite_160():
    # regressao do comportamento antigo: segurar ate 160 chars
    flt = ToolCallFilter()
    chunk = "```json\n" + "a" * 200
    assert flt.feed(chunk) == chunk  # sai inteiro no 1o feed


def test_marker_prefixo_ainda_segura():
    # legado preservado: "tool" pode virar "toolcall:" -> hold
    flt = ToolCallFilter()
    assert flt.feed("to") == ""
    assert flt.mode == "hold"
    assert flt.feed("ken de acesso") == "token de acesso"


# ---------- 2. prewarm + adocao ----------


def test_prewarm_cria_standby_conectada_com_sessao(pool):
    async def go():
        await pool.prewarm()
        st = standby_entry(pool)
        assert standby_key(pool) == "__standby:0__"
        assert st is not None
        assert st.client.connect_calls == 1
        assert st.client.open_calls == 1
        assert st.in_flight == 0  # solta apos conectar
        assert st.standby_sid == "sid-1"  # sessao vazia materializada
        assert p_stats_standby(pool) == 1
    asyncio.run(go())


def p_stats_standby(pool: ConnPool) -> int:
    return pool.stats()["standby"]


def test_primeira_conversa_adota_standby_e_herda_sessao(pool):
    async def go():
        await pool.prewarm()
        standby = standby_entry(pool)
        sid_herdado = standby.standby_sid
        async with pool.acquire("conv:abc") as entry:
            assert entry is standby          # mesma conexao
            assert entry.key == "conv:abc"   # renomeada
            assert standby_key(pool) is None
            assert entry.client.connect_calls == 1  # NAO reconectou
            # sessao herdada: sessions_map preenchido sem open_session novo
            assert server.state["sessions"]["abc"]["sid"] == sid_herdado
            assert entry.client.open_calls == 1  # nenhum open_session extra
        # reabastece: prewarm foi re-disparado pela adocao
        st = None
        for _ in range(30):
            st = standby_entry(pool)
            if st is not None and st.standby_sid is not None:
                break
            await asyncio.sleep(0.05)
        assert st is not None
        assert st.standby_sid == "sid-2"  # nova sessao na nova standby
    asyncio.run(go())


def test_adocao_sem_sessao_continua_funcionando(pool):
    async def go():
        await pool.prewarm()
        standby = standby_entry(pool)
        standby.client.open_session = lambda: (_ for _ in ()).throw(
            RuntimeError("sem sessao"))
        # re-materializacao falhou -> standby segue sem sessao
        standby.standby_sid = None
        async with pool.acquire("conv:x") as entry:
            assert entry is standby
            assert "x" not in server.state["sessions"]  # nada herdado
            # run_chat_round abriria a sessao normalmente (caminho antigo)
    asyncio.run(go())


# ---------- padrao OpenCode: N standbys ----------


def test_prewarm_n2_cria_duas_standbys(pool_n2):
    async def go():
        await pool_n2.prewarm()
        sks = sorted(k for k in pool_n2.entries
                     if k.startswith(pool_n2.STANDBY_PREFIX))
        assert sks == ["__standby:0__", "__standby:1__"]
        assert p_stats_standby(pool_n2) == 2
        # cada uma com sua sessao materializada (sids distintos)
        sids = {pool_n2.entries[k].standby_sid for k in sks}
        assert sids == {"sid-1", "sid-2"}
    asyncio.run(go())


def test_padrao_opencode_aux_e_principal_herdam(pool_n2):
    # dogfood 14/12: OpenCode dispara geracao de titulo (conv:aux, sem
    # tools) e o request principal (conv:main, com tools) quase juntos.
    # Com N=2, os DOIS herdam conexao + sessao — nenhum nasce frio.
    async def go():
        await pool_n2.prewarm()
        async with pool_n2.acquire("conv:aux") as aux:
            assert aux.client.open_calls == 1   # sem open_session novo
            assert server.state["sessions"]["aux"]["sid"] == "sid-1"
        # reposicao das 2 standbys roda em background; espera completar
        for _ in range(40):
            sks = [k for k in pool_n2.entries
                   if k.startswith(pool_n2.STANDBY_PREFIX)]
            if len(sks) == 2 and all(pool_n2.entries[k].standby_sid
                                     for k in sks):
                break
            await asyncio.sleep(0.05)
        async with pool_n2.acquire("conv:main") as main:
            assert main.client.open_calls == 1  # tambem herdou sem abrir
            sid = server.state["sessions"]["main"]["sid"]
            assert sid.startswith("sid-") and sid != "sid-1"
    asyncio.run(go())


# ---------- correcao da degradacao de invokes (review 15/12) ----------


def test_invoke_mine_dedicada_aceita_em_qualquer_stream():
    from muse.client import MuseClient

    c = MuseClient("dummy")
    c._subscribed = {"sid-a", "sid-b"}
    c._stream_to_session = {1: "sid-a"}
    c.dedicated = True
    # invoke chegando no stream 99 (sem mapeamento p/ a sessao do turno):
    # conn dedicada = aceita, venha no stream que vier
    assert c._invoke_mine(99, {"invoke_id": "i1"}, "sid-b") is True
    assert "i1" in c._routed_invokes  # dedupe registrado


def test_invoke_mine_nao_dedicada_stream_desconhecido_rejeita():
    from muse.client import MuseClient

    c = MuseClient("dummy")
    c._subscribed = {"sid-a", "sid-b"}
    c._stream_to_session = {1: "sid-a"}
    c.dedicated = False
    assert c._invoke_mine(99, {"invoke_id": "i2"}, "sid-b") is False


def test_invoke_mine_dedicada_ainda_rejeita_psid_estranho():
    from muse.client import MuseClient

    c = MuseClient("dummy")
    c.dedicated = True
    # defesa contra invokes de outros clientes da CONTA (agente web)
    assert c._invoke_mine(
        1, {"invoke_id": "i3", "session_id": "outra-sessao"},
        "minha-sessao") is False


# ---------- multi-invoke: grace para invokes paralelos (15/12) ----------
#
# Dogfood muse: o modelo emitiu read+shell PARALELOS na mesma resposta;
# chat() fazia `yield ev; return` no 1o invoke — o 2o chegava sem waiter
# e era descartado -> timeout de ~125s no cliente. Agora: sem return, as
# linhas restantes do chunk e os chunks dentro de INVOKE_GRACE_S sao
# consumidos e TODOS os invokes sao entregues.


def _fake_client_chat():
    """MuseClient com rede mockada: chat()/continue_turn() rodam de verdade
    consumindo frames colocados direto na queue do waiter."""
    from muse.client import MuseClient

    c = MuseClient("dummy")
    c._subscribed = {"sid-a"}
    c.dedicated = True
    c._gen = 1
    c.INVOKE_GRACE_S = 0.05
    c.send_calls = []
    c.cancel_calls = []

    async def noop():
        pass

    async def fake_subscribe(sid):
        pass

    async def fake_send(method, path, body, timeout=30):
        c.send_calls.append(path)
        return 7

    async def fake_cancel(sid):
        c.cancel_calls.append(sid)

    c._connect_restored = noop
    c.subscribe = fake_subscribe
    c._send = fake_send
    # caminho de reconexao/cancelamento mockado (nao deve rodar nos
    # fluxos testados — os asserts de send_calls/cancel_calls provam)
    c._disconnect = noop
    c.connect = noop
    c._after_reconnect = noop
    c._cancel_chat = fake_cancel
    return c


def _spy_waiter(c):
    """Intercepta _register pra expor o waiter que chat()/continue_turn()
    criam — os frames de teste sao colocados nessa queue."""
    holder = {}
    orig = c._register

    def spy(pred):
        w = orig(pred)
        holder["w"] = w
        return w

    c._register = spy
    return holder


def _invoke_line(inv_id, cmd):
    return json.dumps({"type": "event", "event": "client.invoke",
                       "payload": {"invoke_id": inv_id,
                                   "command_id": cmd}})


def _chunk(stream_id, *lines):
    return types.SimpleNamespace(
        kind="body_chunk", stream_id=stream_id,
        body=("\n".join(lines) + "\n").encode())


async def _await_waiter(holder, timeout=2.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if "w" in holder:
            return holder["w"]
        await asyncio.sleep(0.005)
    raise AssertionError("chat()/continue_turn() nao registrou waiter")


def test_chat_entrega_dois_invokes_paralelos_no_mesmo_chunk():
    async def go():
        c = _fake_client_chat()
        holder = _spy_waiter(c)
        got = []

        async def consume():
            async for ev in c.chat("sid-a", "rodada"):
                got.append(ev)

        task = asyncio.create_task(consume())
        w = await _await_waiter(holder)
        await w.queue.put(_chunk(7, _invoke_line("i1", "read"),
                                 _invoke_line("i2", "shell")))
        await asyncio.wait_for(task, timeout=5)
        assert [e["payload"]["invoke_id"] for e in got] == ["i1", "i2"]
    asyncio.run(go())


def test_chat_entrega_invokes_paralelos_em_chunks_seguidos():
    # 2o invoke chega num frame DEPOIS do 1o (janela de grace cobre)
    async def go():
        c = _fake_client_chat()
        holder = _spy_waiter(c)
        got = []

        async def consume():
            async for ev in c.chat("sid-a", "rodada"):
                got.append(ev)

        task = asyncio.create_task(consume())
        w = await _await_waiter(holder)
        await w.queue.put(_chunk(7, _invoke_line("i1", "read")))
        await asyncio.sleep(0.01)
        await w.queue.put(_chunk(7, _invoke_line("i2", "shell")))
        await asyncio.wait_for(task, timeout=5)
        assert [e["payload"]["invoke_id"] for e in got] == ["i1", "i2"]
    asyncio.run(go())


def test_chat_invoke_unico_encerra_limpo_apos_grace():
    async def go():
        c = _fake_client_chat()
        holder = _spy_waiter(c)
        got = []

        async def consume():
            async for ev in c.chat("sid-a", "rodada"):
                got.append(ev)

        task = asyncio.create_task(consume())
        w = await _await_waiter(holder)
        await w.queue.put(_chunk(7, _invoke_line("i1", "read")))
        await asyncio.wait_for(task, timeout=5)
        assert [e["payload"]["invoke_id"] for e in got] == ["i1"]
    asyncio.run(go())


def test_continue_turn_entrega_dois_invokes_paralelos():
    async def go():
        c = _fake_client_chat()
        holder = _spy_waiter(c)
        sent = []

        async def fake_invoke(inv_id, payload):
            sent.append(inv_id)

        c.invoke_result = fake_invoke
        got = []

        async def consume():
            async for ev in c.continue_turn("sid-a", []):
                got.append(ev)

        task = asyncio.create_task(consume())
        w = await _await_waiter(holder)
        await w.queue.put(_chunk(7, _invoke_line("i1", "read"),
                                 _invoke_line("i2", "shell")))
        await asyncio.wait_for(task, timeout=5)
        assert [e["payload"]["invoke_id"] for e in got] == ["i1", "i2"]
        assert sent == []  # sem invoke_results pra enviar
    asyncio.run(go())


def test_chat_reset_durante_grace_nao_reenvia_turno():
    # review 15/12 achado 2: reset/disconnected na grace sobrescrevia
    # outcome="invoke" -> _cancel_chat + reconexao + REENVIO do prompt
    # (turno duplicado com invoke ja entregue ao cliente)
    async def go():
        c = _fake_client_chat()
        holder = _spy_waiter(c)
        got = []

        async def consume():
            async for ev in c.chat("sid-a", "rodada"):
                got.append(ev)

        task = asyncio.create_task(consume())
        w = await _await_waiter(holder)
        await w.queue.put(_chunk(7, _invoke_line("i1", "read")))
        await asyncio.sleep(0.01)
        await w.queue.put(types.SimpleNamespace(
            kind="reset", stream_id=0, reset_reason="disconnected"))
        await asyncio.wait_for(task, timeout=5)
        assert [e["payload"]["invoke_id"] for e in got] == ["i1"]
        # NAO reconectou/reenviou: /chat/stream disparado 1 unica vez
        assert c.send_calls.count("/chat/stream") == 1
        assert c.cancel_calls == []  # nao cancelou o turno
    asyncio.run(go())


def test_chat_grace_nao_estendida_por_frames_texto():
    # review 15/12 achado 3: frames nao-invoke durante a grace NAO podem
    # estender a janela (deadline absoluto a partir do 1o invoke)
    async def go():
        c = _fake_client_chat()
        c.INVOKE_GRACE_S = 0.3
        holder = _spy_waiter(c)
        got = []

        async def consume():
            async for ev in c.chat("sid-a", "rodada"):
                got.append(ev)

        task = asyncio.create_task(consume())
        w = await _await_waiter(holder)
        await w.queue.put(_chunk(7, _invoke_line("i1", "read")))

        async def feeder():
            for i in range(12):
                await asyncio.sleep(0.05)
                await w.queue.put(_chunk(7, json.dumps(
                    {"type": "event", "event": "delta.text_append",
                     "payload": {"text": f"txt {i}"}})))

        asyncio.create_task(feeder())
        t0 = time.monotonic()
        await asyncio.wait_for(task, timeout=5)
        elapsed = time.monotonic() - t0
        assert [e["payload"]["invoke_id"] for e in got] == ["i1"]
        # sem deadline absoluto a grace seria estendida ate ~0.9s+
        assert elapsed < 0.55, f"grace estendida: {elapsed:.2f}s"
    asyncio.run(go())


def test_chat_events_entrega_dois_invokes_paralelos():
    # review 15/12 achado 1: o wrapper chat_events() fechava no 1o invoke
    # (completed=True) e o aclose() matava o generator do client ANTES da
    # grace — o multi-invoke nunca chegava ao run_chat_round em producao
    async def go():
        c = _fake_client_chat()
        holder = _spy_waiter(c)

        class FakeReq:
            async def is_disconnected(self):
                return False

        got = []

        async def consume():
            async for kind, ev in server.chat_events(
                    FakeReq(), c, "rodada", session_id="sid-a"):
                if kind == "event":
                    got.append(ev)

        task = asyncio.create_task(consume())
        w = await _await_waiter(holder)
        await w.queue.put(_chunk(7, _invoke_line("i1", "read"),
                                 _invoke_line("i2", "shell")))
        await asyncio.wait_for(task, timeout=5)
        ids = [e["payload"]["invoke_id"] for e in got
               if e.get("event") == "client.invoke"]
        assert ids == ["i1", "i2"]
    asyncio.run(go())


def test_adocao_com_sid_descartado_limpa_subscricao(pool):
    # conversa que ja tem sessao adota a standby e o sid materializado e
    # descartado: o sid morto NAO pode ficar em _subscribed (antes o
    # roteamento estrito rejeitava invokes legitimos -> mine=False ->
    # timeout de ~125s no cliente; log: mine=False no stream da standby)
    async def go():
        server.state["sessions"]["old"] = {
            "sid": "sessao-antiga", "created_at": 1.0, "last_used": 1.0}
        await pool.prewarm()
        st = standby_entry(pool)
        sid_standby = st.standby_sid
        assert sid_standby in st.client._subscribed  # pre-condicao
        async with pool.acquire("conv:old") as entry:
            assert entry is st
            assert entry.client.dedicated is True
            assert sid_standby not in entry.client._subscribed
            assert sid_standby not in (
                entry.client._stream_to_session.values())
            # sid original da conversa preservado
            assert server.state["sessions"]["old"]["sid"] == "sessao-antiga"
    asyncio.run(go())


def test_adocao_sem_sessao_herdada_tambem_dedica(pool):
    async def go():
        await pool.prewarm()
        st = standby_entry(pool)
        st.standby_sid_at = time.monotonic() - 3600  # TTL expirado
        sid_standby = st.standby_sid
        async with pool.acquire("conv:novo") as entry:
            assert entry.client.dedicated is True
            assert sid_standby not in entry.client._subscribed
            assert "novo" not in server.state["sessions"]  # nada herdado
    asyncio.run(go())


def test_expire_stale_conv_descarta_e_preserva():
    from server import _expire_stale_conv, SESSION_RESUME_TTL_S

    sm = server.state.setdefault("sessions", {})
    sm["fresh"] = {"sid": "s-fresh", "created_at": 1.0,
                   "last_used": time.time()}
    sm["stale"] = {"sid": "s-stale", "created_at": 1.0,
                   "last_used": time.time() - SESSION_RESUME_TTL_S - 60}
    _expire_stale_conv(sm, "fresh")
    assert sm["fresh"]["sid"] == "s-fresh"      # fresca: mantida
    _expire_stale_conv(sm, "stale")
    assert "stale" not in sm                    # expirada: descartada
    _expire_stale_conv(sm, "inexistente")       # no-op sem erro


def test_client_criado_para_conv_e_dedicado(pool, monkeypatch, tmp_path):
    async def go():
        # caminho frio sem standby: client criado direto pra conv:*
        async with pool.acquire("conv:cold") as entry:
            assert entry.client.dedicated is True
        # e a standby NAO e dedicada (nao pertence a conversa nenhuma)
        await pool.prewarm()
        st = standby_entry(pool)
        assert st.client.dedicated is False
    asyncio.run(go())


# ---------- regressoes do review (gemini, 14/12) ----------


def test_conversa_com_sessao_existente_nao_perde_sid(pool):
    # BUG sev alta (review item 1-B): adocao sobrescrevia sessions_map
    # de conversas que ja tinham sid (voltaram de idle/restart)
    async def go():
        server.state["sessions"]["old"] = {
            "sid": "sessao-antiga", "created_at": 1.0, "last_used": 1.0}
        await pool.prewarm()
        async with pool.acquire("conv:old") as entry:
            assert entry.key == "conv:old"  # conexao adoptada
            # sid original PRESERVADO (sessao vazia da standby descartada)
            assert server.state["sessions"]["old"]["sid"] == "sessao-antiga"
    asyncio.run(go())


def test_sessao_standby_stale_nao_herdada(pool):
    # BUG sev media (review item 3): sid materializado ha horas pode ter
    # sido reciclado pelo backend — so herda com idade < TTL e ws vivo
    async def go():
        await pool.prewarm()
        standby_entry(pool).standby_sid_at = time.monotonic() - 3600
        async with pool.acquire("conv:stale") as entry:
            assert server.state["sessions"].get("stale") is None
            assert entry.key == "conv:stale"
    asyncio.run(go())


def test_prewarm_segura_inflight_durante_materializacao(pool):
    # BUG sev alta (review item 2): prewarm soltava in_flight ANTES do
    # open_session — conversa podia adotar e conversar DURANTE a
    # materializacao (ws derrubado / invokes rejeitados)
    async def go():
        await pool.prewarm()
        # simula a janela de reposicao: standby consumida (adotada), nova
        # sendo criada em background com open_session lento
        st = standby_entry(pool)
        st.standby_sid = None
        del pool.entries[st.key]
        FakeClient.open_delay = 0.25  # nova instancia tambem fica lenta
        try:
            t = asyncio.create_task(pool.prewarm())
            await asyncio.sleep(0.08)  # connect() rapido, open_session em voo
            assert standby_entry(pool).in_flight == 1  # NAO adotavel
            await t
            assert standby_entry(pool).in_flight == 0  # adotavel
            assert standby_entry(pool).standby_sid == "sid-2"
        finally:
            FakeClient.open_delay = 0.0
    asyncio.run(go())


def test_recheck_nao_sobrescreve_entrada_existente(pool):
    # BUG sev alta (review item 1-A): adocao sem re-check podia
    # sobrescrever entries[conv] criado por outra coroutine no ilock
    async def go():
        await pool.prewarm()
        # pre-existe entrada da conversa (criada pela "coroutine A")
        pre = PoolEntry("conv:abc", FakeClient("d"), "node-0", None)
        pool.entries["conv:abc"] = pre
        # segura o ilock: simula _get B que passou pelo fast-path antes
        # de A criar a entrada
        ilock = pool._init_locks.setdefault("conv:abc", asyncio.Lock())
        async with ilock:
            task = asyncio.create_task(pool._get("conv:abc", True))
            await asyncio.sleep(0.05)  # B travado no ilock
            # A "criou" a entrada enquanto B esperava
            pool.entries["conv:abc"] = pre
        got = await task
        assert got is pre                       # re-check devolveu a de A
        assert got.in_flight == 1
        assert standby_key(pool) is not None    # standby NAO foi adotada
        assert "abc" not in server.state["sessions"]
    asyncio.run(go())


def test_segunda_conversa_fresh_quando_nao_ha_standby(pool):
    async def go():
        async with pool.acquire("conv:x") as e1:
            pass
        async with pool.acquire("conv:y") as e2:
            assert e2.key == "conv:y"
            assert e2 is not e1
            assert e2.client.connect_calls == 1  # criada e conectada agora
    asyncio.run(go())


# ---------- 3. sweeper nao fecha standby ----------


def test_close_idle_preserva_standby(pool, monkeypatch):
    async def go():
        # entradas manuais: standby + conversa idle (sem tocar em prewarm,
        # pra nao depender do timing do reabastecimento em background)
        st = PoolEntry("__standby:0__", FakeClient("d"), "node-0", 0)
        pool.entries["__standby:0__"] = st
        e = PoolEntry("conv:old", FakeClient("d"), "node-1", 1)
        pool.entries["conv:old"] = e
        st.last_used = time.monotonic() - 2.0
        e.last_used = time.monotonic() - 2.0
        monkeypatch.setenv("MUSE_IDLE_CLOSE", "1")
        await pool._close_idle()
        assert "conv:old" not in pool.entries
        assert "__standby:0__" in pool.entries
        assert not st.client.closed
        assert e.client.closed
    asyncio.run(go())


# ---------- 4. cache compartilhado de token ----------


def test_cache_compartilhado_evita_refetch():
    from muse.client import MuseClient, TOKEN_TTL_S

    shared = {"lock": __import__("threading").Lock()}
    calls = {"n": 0}
    c1 = MuseClient("dummy", shared=shared)
    c2 = MuseClient("dummy", shared=shared)

    def fake_remote(self):
        calls["n"] += 1
        self._vm_id = "vm-1"
        return "tok-1", "not-1"

    c1._fetch_token_remote = lambda: fake_remote(c1)
    c2._fetch_token_remote = lambda: fake_remote(c2)

    t1 = c1._fresh_token()
    assert t1 == ("tok-1", "not-1")
    # 2a conexao: cache fresco -> sem chamada remota
    t2 = c2._fresh_token()
    assert t2 == ("tok-1", "not-1")
    assert calls["n"] == 1
    assert c2._vm_id == "vm-1"  # vm_id herdado do cache
    # force=True ignora o cache (auth quebrada)
    t3 = c2._fresh_token(force=True)
    assert calls["n"] == 2
    # cache expirado: refetch
    shared["at"] = time.time() - (TOKEN_TTL_S + 10)
    c2._fresh_token()
    assert calls["n"] == 3


def test_fresh_token_sem_cache_continua_funcionando():
    from muse.client import MuseClient

    c = MuseClient("dummy")
    c._fetch_token_remote = lambda: ("t", "n")
    assert c._fresh_token() == ("t", "n")
    assert os.environ.get("MUSE_PREWARM") in (None, "0", "1")  # sanity
