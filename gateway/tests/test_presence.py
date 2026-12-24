"""Testes da presenca persistente read-only (spec v1, 16/12/2026).

Padrao do repo: funcoes puras + fake/monkeypatch, nenhuma rede real.
O invoke web de ponta a ponta e teste manual pos-deploy do operador.
"""

import asyncio
import json
import os
import sys
import zipfile
from contextlib import asynccontextmanager
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import server  # noqa: E402
from muse import presence  # noqa: E402
from muse.client import MuseClient  # noqa: E402
from muse.presence import (  # noqa: E402
    PresenceDenied,
    PresenceExecutor,
    build_commands,
    check_denied,
    dispatch_invokes,
    load_or_create_node_id,
    presence_enabled,
    presence_loop,
    read_text_capped,
    resolve_path,
    roots_from_env,
    zip_list_capped,
    zip_read_text_capped,
)
from muse.transport import Response  # noqa: E402


@pytest.fixture()
def root(tmp_path):
    r = tmp_path / "Downloads"
    r.mkdir()
    (r / "ola.txt").write_text("ola mundo", encoding="utf-8")
    return r


def make_executor(root, **kw):
    stats = {"presence_invokes": 0, "presence_denied": 0}
    return PresenceExecutor([root], stats=stats, **kw), stats


def make_zip(path, members):
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as zf:
        for name, data in members.items():
            zf.writestr(name, data)
    return path


# ---------- flag / raizes / node_id ----------

def test_presence_flag_default_off():
    assert presence_enabled({}) is False
    assert presence_enabled({"MUSE_PRESENCE": "0"}) is False
    assert presence_enabled({"MUSE_PRESENCE": "1"}) is True
    assert presence_enabled({"MUSE_PRESENCE": " true "}) is True


def test_roots_from_env_separadas_por_ponto_e_virgula():
    roots = roots_from_env({"MUSE_PRESENCE_ROOTS": r"C:\a; D:\b "})
    assert roots == [Path(r"C:\a"), Path(r"D:\b")]
    assert roots_from_env({}) == [Path.home() / "Downloads"]


def test_node_id_persiste_e_corrompido_gera_novo(tmp_path):
    f = tmp_path / "presence-node.json"
    first = load_or_create_node_id(f)
    assert load_or_create_node_id(f) == first
    f.write_text("lixo", encoding="utf-8")
    assert load_or_create_node_id(f) != first


# ---------- contencao ----------

def test_resolve_dentro_e_relativo(root):
    assert resolve_path(str(root / "ola.txt"), [root]) == \
        Path(os.path.realpath(root / "ola.txt"))
    assert resolve_path("ola.txt", [root]).name == "ola.txt"
    assert resolve_path(str(root), [root]) == Path(os.path.realpath(root))


def test_resolve_escape_ponto_ponto_e_absoluto_fora(root, tmp_path):
    with pytest.raises(PresenceDenied):
        resolve_path(str(root / ".." / "segredo.txt"), [root])
    with pytest.raises(PresenceDenied):
        resolve_path(str(tmp_path / "fora.txt"), [root])
    with pytest.raises(PresenceDenied):
        resolve_path("../fora.txt", [root])


def test_resolve_unc_e_ads_rejeitados(root):
    with pytest.raises(PresenceDenied):
        resolve_path(r"\\servidor\share\arquivo.txt", [root])
    with pytest.raises(PresenceDenied):
        resolve_path(str(root / "ola.txt") + ":segredo", [root])


def test_resolve_symlink_para_fora_rejeitado(root, tmp_path):
    fora = tmp_path / "fora.txt"
    fora.write_text("segredo", encoding="utf-8")
    link = root / "atalho.txt"
    try:
        os.symlink(fora, link)
    except OSError:
        pytest.skip("sem permissao para symlink neste ambiente")
    with pytest.raises(PresenceDenied):
        resolve_path(str(link), [root])


def test_denylist_nomes_e_prefixos(root):
    for nome in (".env", ".env.local", "gateway-api-key.txt",
                 "gateway-nodes.json", "presence-node.json",
                 "cookies-muse.txt", "id_rsa", "id_rsa.pub",
                 ".git-credentials"):
        assert check_denied(root / nome) is True, nome
    assert check_denied(root / ".ssh" / "config") is True
    assert check_denied(root / "Chrome" / "Default" / "Cookies") is True
    assert check_denied("pasta/.env") is True  # membro de zip
    assert check_denied(root / "ola.txt") is False
    with pytest.raises(PresenceDenied):
        resolve_path(str(root / ".env"), [root])


# ---------- caps de leitura ----------

def test_read_text_offset_limit_e_truncamento(root):
    f = root / "ola.txt"
    out = read_text_capped(f, offset=4, limit=3)
    assert out["text"] == "mun"
    assert out["truncated"] is True
    assert out["next_offset"] == 7
    out = read_text_capped(f)
    assert out["text"] == "ola mundo" and out["truncated"] is False


def test_read_text_limit_acima_do_cap_e_limitado(root):
    f = root / "grande.txt"
    f.write_bytes(b"a" * 100)
    out = read_text_capped(f, limit=10 ** 9, max_bytes=10)
    assert out["bytes_read"] == 10 and out["truncated"] is True


# ---------- zip ----------

def test_zip_list_e_read_text(root):
    z = make_zip(root / "a.zip", {"dentro.txt": "conteudo do zip",
                                  "pasta/outro.txt": "outro"})
    out = zip_list_capped(z)
    assert [m["name"] for m in out["members"]] == \
        ["dentro.txt", "pasta/outro.txt"]
    assert out["members"][0]["size"] == len("conteudo do zip")
    out = zip_read_text_capped(z, "dentro.txt", limit=8)
    assert out["text"] == "conteudo" and out["truncated"] is True


def test_zip_membro_denylist_omitido_e_negado(root):
    z = make_zip(root / "a.zip", {".env": "SEGREDO=1", "ok.txt": "ok"})
    assert [m["name"] for m in zip_list_capped(z)["members"]] == ["ok.txt"]
    with pytest.raises(PresenceDenied):
        zip_read_text_capped(z, ".env")


def test_zip_bomb_total_e_ratio_rejeitados(root):
    z = make_zip(root / "a.zip", {"a.txt": "x" * 5000})
    with pytest.raises(PresenceDenied):
        zip_list_capped(z, max_total=1000)
    bomba = make_zip(root / "b.zip", {"zeros.bin": b"\x00" * 200_000})
    with pytest.raises(PresenceDenied):
        zip_list_capped(bomba)


def test_zip_invalido_e_membro_ausente(root):
    ex, _stats = make_executor(root)
    out = ex.execute("zip_list", {"path": "ola.txt"})
    assert out["ok"] is False and "zip" in out["error"]
    z = make_zip(root / "a.zip", {"a.txt": "a"})
    out = ex.execute("zip_read_text", {"path": str(z), "member": "nada"})
    assert out["ok"] is False


# ---------- executor ----------

def test_executor_list_stat_read_e_auditoria(root, capsys):
    (root / ".env").write_text("SEGREDO=1", encoding="utf-8")
    ex, stats = make_executor(root)
    out = ex.execute("list_dir", {"path": str(root)})
    assert out["ok"] is True
    assert [e["name"] for e in out["entries"]] == ["ola.txt"]
    out = ex.execute("stat", {"path": "ola.txt"})
    assert out["ok"] is True and out["size"] == 9
    out = ex.execute("read_text", {"path": "ola.txt"})
    assert out["text"] == "ola mundo"
    assert stats == {"presence_invokes": 3, "presence_denied": 0}
    assert "[presence] cmd=read_text" in capsys.readouterr().out


def test_executor_fora_da_raiz_denied_e_conta(root, tmp_path, capsys):
    ex, stats = make_executor(root)
    out = ex.execute("read_text", {"path": str(tmp_path / "x.txt")})
    assert out["ok"] is False and "fora" in out["error"]
    assert stats["presence_denied"] == 1
    assert "[presence] denied" in capsys.readouterr().out


def test_executor_comando_desconhecido_e_params_invalidos(root):
    ex, _stats = make_executor(root)
    assert ex.execute("shell", {"path": str(root)})["ok"] is False
    assert ex.execute("read_text", {})["ok"] is False
    assert ex.execute("read_text", "nao-e-dict")["ok"] is False
    assert ex.execute("read_text",
                      {"path": "ola.txt", "limit": -1})["ok"] is False


def test_executor_rate_limit_janela_deslizante(root):
    agora = [1000.0]
    ex, stats = make_executor(root, rate_limit=2,
                              clock=lambda: agora[0])
    assert ex.execute("stat", {"path": "ola.txt"})["ok"] is True
    assert ex.execute("stat", {"path": "ola.txt"})["ok"] is True
    out = ex.execute("stat", {"path": "ola.txt"})
    assert out == {"ok": False, "error": "rate_limited"}
    assert stats["presence_denied"] == 1
    agora[0] += 61.0  # janela deslizou: libera de novo
    assert ex.execute("stat", {"path": "ola.txt"})["ok"] is True


def test_build_commands_so_read_only_timeout_curto(root):
    cmds = build_commands([root])
    assert set(cmds) == {"list_dir", "stat", "read_text",
                         "zip_list", "zip_read_text"}
    assert all(c["timeout_ms"] == 10000 for c in cmds.values())
    assert str(root) in cmds["read_text"]["description"]


# ---------- dispatcher / client_invokes ----------

class FakePresenceClient:
    def __init__(self, payloads):
        self.payloads = payloads
        self.results = []
        self.ws = object()

    async def client_invokes(self):
        for payload in self.payloads:
            yield payload

    async def invoke_result(self, invoke_id, payload):
        self.results.append((invoke_id, payload))
        return {"status": 200}


def test_dispatcher_executa_e_responde_invoke_result(root):
    ex, stats = make_executor(root)
    client = FakePresenceClient([{
        "invoke_id": "inv-1", "command_id": "read_text",
        "params_json": json.dumps({"path": "ola.txt"}),
    }, {
        "invoke_id": "inv-2", "command_id": "read_text",
        "params_json": json.dumps({"path": "../fora.txt"}),
    }])
    asyncio.run(dispatch_invokes(client, ex))
    results = dict(client.results)
    assert results["inv-1"]["ok"] is True
    assert results["inv-1"]["text"] == "ola mundo"
    assert results["inv-2"]["ok"] is False  # erro legivel p/ o modelo
    assert stats["presence_invokes"] == 2


def test_dispatcher_dedup_invoke_repetido_usa_cache(root):
    ex, stats = make_executor(root)
    payload = {"invoke_id": "inv-1", "command_id": "read_text",
               "params_json": json.dumps({"path": "ola.txt"})}
    client = FakePresenceClient([payload, dict(payload)])
    asyncio.run(dispatch_invokes(client, ex))
    assert len(client.results) == 2  # responde os dois...
    assert client.results[0][1] == client.results[1][1]
    assert stats["presence_invokes"] == 1  # ...executando uma vez so


def test_client_invokes_parseia_ndjson_e_termina_no_reset():
    client = MuseClient("dummy-cookies.txt")

    async def collect():
        got = []

        async def consume():
            async for payload in client.client_invokes():
                got.append(payload)

        task = asyncio.create_task(consume())
        await asyncio.sleep(0)  # waiter registrado
        waiter = client._waiters[-1]
        invoke = {"type": "event", "event": "client.invoke",
                  "payload": {"invoke_id": "inv-9",
                              "command_id": "list_dir",
                              "params_json": "{}"}}
        delta = {"type": "event", "event": "delta.text_append",
                 "payload": {"text": "oi"}}
        body = (json.dumps(delta) + "\n"
                + json.dumps(invoke) + "\n").encode()
        waiter.queue.put_nowait(Response(kind="body_chunk", stream_id=1,
                                         body=body))
        waiter.queue.put_nowait(Response(kind="reset", stream_id=0,
                                         reset_reason="disconnected"))
        await asyncio.wait_for(task, timeout=2)
        return got

    got = asyncio.run(collect())
    assert got == [{"invoke_id": "inv-9", "command_id": "list_dir",
                    "params_json": "{}"}]
    assert client._waiters == []  # waiter removido no finally


# ---------- supervisor ----------

class FakeSupervisorClient(FakePresenceClient):
    """Cai na 1a conexao (ws vira None), fica na 2a ate cancelar."""

    def __init__(self):
        super().__init__([])
        self.connects = 0
        self.registers = []
        self.closed = False
        self.ws = None

    async def connect(self, force_new_token=False):
        self.connects += 1
        self.ws = object()

    async def register_device_commands(self, commands, node_id,
                                       display_name="muse-gateway"):
        self.registers.append((set(commands), node_id, display_name))
        if self.connects == 1:
            self.ws = None  # heartbeat derrubou logo apos registrar
        return {}

    async def client_invokes(self):
        while self.ws is not None:
            await asyncio.sleep(0.01)
        if False:
            yield {}

    async def close(self):
        self.closed = True
        self.ws = None


def test_supervisor_reconecta_e_reregistra(root, capsys):
    ex, _stats = make_executor(root)
    client = FakeSupervisorClient()
    sleeps = []

    async def fake_sleep(delay):
        sleeps.append(delay)
        await asyncio.sleep(0.01)

    async def run():
        task = asyncio.create_task(presence_loop(
            client, node_id="node-presenca-1", executor=ex,
            tick_s=0.01, sleep=fake_sleep, jitter=lambda a, b: 0))
        for _ in range(200):
            if client.connects >= 2:
                break
            await asyncio.sleep(0.01)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(run())
    assert client.connects >= 2
    assert len(client.registers) >= 2
    cmds, node_id, display = client.registers[0]
    assert cmds == {"list_dir", "stat", "read_text",
                    "zip_list", "zip_read_text"}
    assert (node_id, display) == ("node-presenca-1",
                                  "muse-gateway-presence")
    assert 5.0 in sleeps  # backoff inicial antes de reconectar
    assert client.closed is True  # shutdown fecha o client dedicado
    assert "[presence] reconectado (1)" in capsys.readouterr().out


# ---------- /healthz ----------

def test_healthz_expoe_contadores_presence(monkeypatch):
    class FakeClient:
        ws = object()
        _vm_id = "vm-1"

        async def request(self, method, path, timeout=None):
            return 200, b"{}"

    class FakePool:
        def stats(self):
            return {"entries": 1}

        @asynccontextmanager
        async def acquire(self, key):
            yield type("E", (), {"client": FakeClient()})()

    monkeypatch.setitem(server.state, "pool", FakePool())
    monkeypatch.setitem(server.state, "session", "auto")
    monkeypatch.setitem(presence.PRESENCE_STATS, "presence_invokes", 7)
    monkeypatch.setitem(presence.PRESENCE_STATS, "presence_denied", 2)
    out = asyncio.run(server.healthz())
    assert out["presence_invokes"] == 7
    assert out["presence_denied"] == 2
