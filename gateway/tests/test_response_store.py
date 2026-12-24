"""Testes do pacote de resiliencia (16/12): store persistente de
previous_response_id + journal de turnos em voo.

Cenario alvo: queda de energia/internet mata o gateway; depois do
restart, previous_response_id antigo continua valendo e o journal
aponta os turnos que morreram em voo.
"""

import asyncio
import json
import sys
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import server  # noqa: E402
from muse import responses_bridge as rb  # noqa: E402
from muse.response_store import ResponseStore, default_db_path  # noqa: E402

MSGS = [{"role": "system", "content": "sys"},
        {"role": "user", "content": "primeira"},
        {"role": "assistant", "content": "resposta"}]


@pytest.fixture()
def store(tmp_path):
    s = ResponseStore(tmp_path / "responses_store.db")
    yield s
    s.close()


# ---------- store: persistencia ----------

def test_persiste_atraves_de_restart(tmp_path):
    path = tmp_path / "responses_store.db"
    s1 = ResponseStore(path)
    assert s1.put("resp_1", MSGS) is True
    s1.close()  # "queda": processo morre, so o arquivo fica
    s2 = ResponseStore(path)
    try:
        assert s2.get("resp_1") == MSGS
    finally:
        s2.close()


def test_get_desconhecido_e_none(store):
    assert store.get("resp_nada") is None


def test_get_retorna_copia_mutavel(store):
    store.put("resp_1", MSGS)
    got = store.get("resp_1")
    got.append({"role": "user", "content": "mutacao do chamador"})
    assert store.get("resp_1") == MSGS


def test_reput_sobrescreve_e_vai_pro_fim_da_fila(tmp_path):
    s = ResponseStore(tmp_path / "db.sqlite", max_entries=2)
    try:
        s.put("a", MSGS)
        s.put("b", MSGS)
        s.put("a", [{"role": "user", "content": "novo"}])
        s.put("c", MSGS)  # FIFO: sai b (a foi renovado), nao a
        assert s.get("b") is None
        assert s.get("a") == [{"role": "user", "content": "novo"}]
        assert s.get("c") == MSGS
    finally:
        s.close()


def test_unicode_preservado(store):
    msgs = [{"role": "user", "content": "acao com acento"}]
    store.put("resp_u", msgs)
    assert store.get("resp_u") == msgs


# ---------- store: politica FIFO / teto / TTL ----------

def test_fifo_200_entradas(store):
    for i in range(205):
        store.put(f"resp_{i}", [{"role": "user", "content": "x"}])
    assert len(store) == 200
    assert store.get("resp_0") is None
    assert store.get("resp_4") is None
    assert store.get("resp_5") is not None
    assert store.get("resp_204") is not None


def test_teto_bytes_total_expulsa_fifo(tmp_path):
    s = ResponseStore(tmp_path / "db.sqlite", max_bytes=300)
    try:
        grande = [{"role": "user", "content": "x" * 120}]
        for rid in ("a", "b", "c"):
            assert s.put(rid, grande) is True
        assert s.total_bytes() <= 300
        assert s.get("a") is None
        assert s.get("c") is not None
    finally:
        s.close()


def test_payload_acima_do_teto_nao_guarda(tmp_path):
    s = ResponseStore(tmp_path / "db.sqlite", max_bytes=100)
    try:
        assert s.put("gigante",
                     [{"role": "user", "content": "x" * 200}]) is False
        assert s.get("gigante") is None
        assert len(s) == 0
    finally:
        s.close()


def test_ttl_purge_no_get(store):
    agora = time.time()
    store.put("velho", MSGS, now=agora - store.ttl_s - 1)
    store.put("novo", MSGS, now=agora)
    assert store.get("velho", now=agora) is None
    assert store.get("novo", now=agora) == MSGS
    assert len(store) == 1


def test_ttl_purge_no_write(store):
    agora = time.time()
    store.put("velho", MSGS, now=agora - store.ttl_s - 1)
    store.put("novo", MSGS, now=agora)
    assert len(store) == 1


def test_dentro_do_ttl_sobrevive(store):
    agora = time.time()
    store.put("resp_1", MSGS, now=agora - store.ttl_s + 60)
    assert store.get("resp_1", now=agora) == MSGS


def test_clear(store):
    store.put("a", MSGS)
    store.clear()
    assert len(store) == 0 and store.get("a") is None


# ---------- store: corrupcao / caminho ----------

def test_db_corrompido_recria(tmp_path):
    path = tmp_path / "responses_store.db"
    path.write_bytes(b"isto nao e um sqlite" * 50)
    s = ResponseStore(path)
    try:
        assert s.put("resp_1", MSGS) is True
        assert s.get("resp_1") == MSGS
    finally:
        s.close()
    assert list(tmp_path.glob("responses_store.db.corrupt-*"))


def test_default_path_respeita_env(monkeypatch, tmp_path):
    monkeypatch.setenv("MUSE_RESPONSES_DB", str(tmp_path / "x.db"))
    assert default_db_path() == tmp_path / "x.db"
    monkeypatch.delenv("MUSE_RESPONSES_DB")
    monkeypatch.setenv("MUSE_STATE_DIR", str(tmp_path))
    assert default_db_path() == tmp_path / "responses_store.db"


def test_cria_diretorio_pai(tmp_path):
    s = ResponseStore(tmp_path / "sub" / "dir" / "db.sqlite")
    try:
        assert s.put("a", MSGS) is True
    finally:
        s.close()


# ---------- integracao com o bridge ----------

def test_previous_response_id_sobrevive_restart_do_bridge(tmp_path):
    path = tmp_path / "responses_store.db"
    s1 = ResponseStore(path)
    old = rb._set_store(s1)
    try:
        rb.remember_response("resp_antes_da_queda", MSGS)
    finally:
        rb._set_store(old)
        s1.close()
    s2 = ResponseStore(path)
    old = rb._set_store(s2)
    try:
        chat = rb.responses_request_to_openai({
            "instructions": "sys",
            "previous_response_id": "resp_antes_da_queda",
            "input": [{"type": "message", "role": "user",
                       "content": "segunda"}]})
        assert chat["messages"] == MSGS + [
            {"role": "user", "content": "segunda"}]
    finally:
        rb._set_store(old)
        s2.close()


# ---------- journal de turnos ----------

def _escreve_journal(path, eventos):
    path.write_text(
        "".join(json.dumps(e) + "\n" for e in eventos),
        encoding="utf-8")


def test_journal_start_end_sem_orfao(tmp_path):
    path = tmp_path / "turns_journal.jsonl"
    _escreve_journal(path, [
        {"ev": "start", "id": "1", "ts": 1.0, "pck": "a",
         "session": "s1"},
        {"ev": "end", "id": "1", "ts": 2.0}])
    assert server._journal_orphans(path) == []


def test_journal_orfao_detectado(tmp_path):
    path = tmp_path / "turns_journal.jsonl"
    _escreve_journal(path, [
        {"ev": "start", "id": "1", "ts": 1.0, "pck": "a",
         "session": "s1"},
        {"ev": "start", "id": "2", "ts": 1.5, "pck": "b",
         "session": "s2"},
        {"ev": "end", "id": "2", "ts": 2.0}])
    orfaos = server._journal_orphans(path)
    assert [o["id"] for o in orfaos] == ["1"]
    assert orfaos[0]["pck"] == "a"


def test_journal_linha_cortada_nao_esconde_orfao(tmp_path):
    path = tmp_path / "turns_journal.jsonl"
    _escreve_journal(path, [
        {"ev": "start", "id": "1", "ts": 1.0, "pck": "a",
         "session": "s1"}])
    with open(path, "a", encoding="utf-8") as f:
        f.write('{"ev": "end", "id": "1", "ts":')
    assert [o["id"] for o in server._journal_orphans(path)] == ["1"]


def test_journal_end_sem_id_fecha_mais_antigo(tmp_path):
    path = tmp_path / "turns_journal.jsonl"
    _escreve_journal(path, [
        {"ev": "start", "ts": 1.0, "pck": "a", "session": "s1"},
        {"ev": "start", "ts": 1.5, "pck": "b", "session": "s2"},
        {"ev": "end", "ts": 2.0}])
    orfaos = server._journal_orphans(path)
    assert [o["pck"] for o in orfaos] == ["b"]


def test_journal_boot_loga_e_rota(tmp_path, capsys):
    path = tmp_path / "turns_journal.jsonl"
    _escreve_journal(path, [
        {"ev": "start", "id": "1", "ts": 1.0, "pck": "conv-x",
         "session": "s1"}])
    orfaos = server._journal_check_boot(path)
    assert len(orfaos) == 1
    out = capsys.readouterr().out
    assert "[resilience] 1 turno(s) interrompido(s)" in out
    assert "conv-x" in out
    assert not path.exists()
    assert (tmp_path / "turns_journal.jsonl.old").exists()


def test_journal_boot_sem_arquivo_e_noop(tmp_path):
    assert server._journal_check_boot(
        tmp_path / "turns_journal.jsonl") == []


def test_journal_boot_limpo_rota_sem_log(tmp_path, capsys):
    path = tmp_path / "turns_journal.jsonl"
    _escreve_journal(path, [
        {"ev": "start", "id": "1", "ts": 1.0, "pck": "a",
         "session": "s1"},
        {"ev": "end", "id": "1", "ts": 2.0}])
    assert server._journal_check_boot(path) == []
    assert "interrompido" not in capsys.readouterr().out
    assert (tmp_path / "turns_journal.jsonl.old").exists()


def test_run_chat_round_journala_start_e_end(tmp_path, monkeypatch):
    journal = tmp_path / "turns_journal.jsonl"
    monkeypatch.delenv("MUSE_TURNS_JOURNAL", raising=False)
    monkeypatch.setattr(server, "_state_file",
                        lambda name: tmp_path / name)

    async def fake_impl(request, body, protocol, result):
        yield ("text", "ola")
        result["text"] = "ola"
        result["calls"] = None

    monkeypatch.setattr(server, "_run_chat_round_impl", fake_impl)
    result = {}
    body = {"messages": [{"role": "user", "content": "oi"}],
            "user": "pck-teste"}

    async def collect():
        return [x async for x in
                server.run_chat_round(None, body, "openai", result)]

    assert asyncio.run(collect()) == [("text", "ola")]
    eventos = [json.loads(l) for l in
               journal.read_text(encoding="utf-8").splitlines()]
    assert [e["ev"] for e in eventos] == ["start", "end"]
    assert eventos[0]["id"] == eventos[1]["id"]
    assert eventos[0]["pck"] == "pck-teste"
    assert eventos[0]["session"]
    assert eventos[1]["ok"] is True
    assert server._journal_orphans(journal) == []


def test_run_chat_round_journala_end_em_erro(tmp_path, monkeypatch):
    journal = tmp_path / "turns_journal.jsonl"
    monkeypatch.delenv("MUSE_TURNS_JOURNAL", raising=False)
    monkeypatch.setattr(server, "_state_file",
                        lambda name: tmp_path / name)

    async def fake_impl(request, body, protocol, result):
        yield ("text", "parcial")
        raise RuntimeError("backend caiu")

    monkeypatch.setattr(server, "_run_chat_round_impl", fake_impl)

    async def collect():
        return [x async for x in server.run_chat_round(
            None, {"messages": []}, "openai", {})]

    with pytest.raises(RuntimeError):
        asyncio.run(collect())
    eventos = [json.loads(l) for l in
               journal.read_text(encoding="utf-8").splitlines()]
    assert [e["ev"] for e in eventos] == ["start", "end"]
    assert eventos[1]["ok"] is False
    assert server._journal_orphans(journal) == []
