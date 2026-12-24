# -*- coding: utf-8 -*-
"""Purga de invokes orfaos em duas fases (commit pos-fa33ca2).

Fase 1 (110s): erro best-effort ao backend, registro MANTIDO em pending
para aceitar resultado tardio legitimo. Fase 2 (360s): remocao definitiva.
O purge em fase unica criava corrida com cliente legitimo lento — comando
de 115s levava erro aos 110s e o resultado real aos 115s virava "invoke
desconhecido".
"""
import time

from server import _purge_expired_invokes


class _FakeEntry:
    def __init__(self):
        self.pending_invoke_ids = set()
        self.client = type("C", (), {"ws": None, "_closed": True})()


def _rec(age_s: float, entry=None):
    return {"invoke_id": "inv-1", "created_at": time.time() - age_s,
            "entry": entry}


def test_purge_fase1_envia_erro_e_mantem_registro():
    e = _FakeEntry()
    e.pending_invoke_ids.add("inv-1")
    pending = {"inv-1": _rec(115.0, e)}
    _purge_expired_invokes(pending)
    # registro MANTIDO: resultado tardio legitimo ainda casa
    assert "inv-1" in pending
    rec = pending["inv-1"]
    assert rec.get("notified") is True
    # entry liberada contra eviction
    assert "inv-1" not in e.pending_invoke_ids


def test_purge_fase1_nao_renotifica():
    e = _FakeEntry()
    pending = {"inv-1": _rec(115.0)}
    pending["inv-1"]["notified"] = True  # ja notificado antes
    _purge_expired_invokes(pending)
    assert "inv-1" in pending  # dentro do TTL full: continua pendendo


def test_purge_fase2_remove_definitivamente():
    pending = {"inv-1": _rec(400.0)}
    pending["inv-1"]["notified"] = True
    _purge_expired_invokes(pending)
    assert "inv-1" not in pending


def test_purge_nao_mexe_em_invoke_recente():
    pending = {"inv-1": _rec(5.0)}
    _purge_expired_invokes(pending)
    assert "inv-1" in pending
    assert "notified" not in pending["inv-1"]


def test_purge_resultado_tardio_casa_depois_da_fase1():
    # cenario da corrida: cliente legitimo lento — fase 1 notifica aos
    # 110s, resultado real chega aos 115s e AINDA esta em pending
    e = _FakeEntry()
    pending = {"inv-1": _rec(110.5, e)}
    _purge_expired_invokes(pending)  # fase 1
    assert "inv-1" in pending        # pop do run_chat_round vai casar


def test_send_expired_error_nunca_propaga_e_passa_reason():
    # dogfood e2e C3: erro de orphan-por-flatten manda reason custom e
    # NUNCA propaga excecao (best-effort — o turno ja morreu)
    import asyncio
    from server import _send_expired_error

    got = {}

    class _Cli:
        async def invoke_result(self, inv_id, payload):
            got["id"] = inv_id
            got["payload"] = payload
            raise RuntimeError("conn morta")

    asyncio.run(_send_expired_error(_Cli(), "inv-9",
                                    "unroutable: flatten"))  # nao levanta
    assert got["id"] == "inv-9"
    assert got["payload"] == {"error": "unroutable: flatten"}


def test_default_reason_resultado_desconhecido():
    # review externo 16/12: o gateway so sabe que o RESULTADO nao chegou —
    # nunca que a ferramenta falhou; "gateway timeout" induzia retry cego
    # de escrita (duplicacao). O default tem que dizer resultado
    # desconhecido e mandar verificar o alvo antes de repetir.
    import asyncio
    from server import _RESULT_UNKNOWN, _send_expired_error

    assert "RESULTADO DESCONHECIDO" in _RESULT_UNKNOWN
    assert "verifique o estado" in _RESULT_UNKNOWN

    got = {}

    class _Cli:
        async def invoke_result(self, inv_id, payload):
            got["payload"] = payload

    asyncio.run(_send_expired_error(_Cli(), "inv-1"))  # sem reason = default
    assert got["payload"] == {"error": _RESULT_UNKNOWN}


def test_orfao_flatten_compoe_resultado_desconhecido():
    # o pior caso do review: flatten sem tool_results costuma significar
    # execução JÁ ocorrida com resultado malformado — o erro composto tem
    # que carregar a semantica de resultado desconhecido, nao "falhou"
    import asyncio
    from server import _RESULT_UNKNOWN
    with open("server.py", encoding="utf-8") as f:
        src = f.read()
    # o call site do flatten tem que compor o motivo com a semantica nova
    assert '"tool_results reconheciveis. " + _RESULT_UNKNOWN' in src
    assert _RESULT_UNKNOWN.startswith("[gateway]")


def test_invoke_result_none_vira_result_unknown():
    # ramo latente ok=False: se um dia usado para "resultado nao obtido",
    # nao pode nascer com semantica de falha definitiva (client_failed)
    import json as _json
    from muse.client import MuseClient

    got = {}

    async def fake_request(self, method, path, body=None, **kw):
        got["body"] = body
        return 200, b"{}"

    c = MuseClient.__new__(MuseClient)
    c.request = fake_request.__get__(c, MuseClient)
    import asyncio
    asyncio.run(c.invoke_result("inv-x", None))
    body = _json.loads(got["body"])
    assert body["ok"] is False
    assert body["error"]["code"] == "result_unknown"
    assert "verifique" in body["error"]["message"]
