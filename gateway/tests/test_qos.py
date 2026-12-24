# -*- coding: utf-8 -*-
"""QoS 15/12: isolamento por user na conv_key, disciplina de paralelismo,
contadores de resgate e defaults de timeout via env.
"""
import hashlib

import server
from server import compute_conv_key, _nudge_delivery, _RESCUE, AGENT_DISCIPLINE, \
    _tool_choice_mode


def _body(user=None):
    b = {"messages": [
        {"role": "system", "content": "sys fixo"},
        {"role": "user", "content": "primeira mensagem da conversa"},
    ]}
    if user:
        b["user"] = user
    return b


def test_conv_key_sem_user_hash_identico_ao_pre_10af867():
    # achado 1 ALTA do review gemini: sem user, o seed tem que ser
    # EXATAMENTE o da formula anterior — mudar 1 byte orfana todas as
    # entradas de sessions.json no restart (teste do gemini era
    # tautologia; este compara contra o hash antigo explicitamente)
    body = _body()
    norm = server.bridge.openai_messages_to_norm(body["messages"])
    sys_text = "\n".join(e.get("text", "").strip() for e in norm
                         if e.get("role") == "system" and e.get("text"))
    first_user = next(e["text"].strip() for e in norm
                      if e.get("role") == "user" and e.get("text", "").strip())
    seed_antigo = f"{sys_text}\n---\n{first_user}"
    esperado = hashlib.sha256(seed_antigo.encode("utf-8")).hexdigest()[:24]
    assert compute_conv_key(body, "openai") == esperado


def test_conv_key_users_diferentes_nao_colidem():
    # 2 scripts/clientes com system+1a user IDENTICOS: antes caian na
    # mesma sessao emaranhada (dogfood trunc repetiu respostas)
    k1 = compute_conv_key(_body("cliente-a"), "openai")
    k2 = compute_conv_key(_body("cliente-b"), "openai")
    assert k1 != k2


def test_conv_key_mesmo_user_estavel():
    assert compute_conv_key(_body("cliente-a"), "openai") == \
        compute_conv_key(_body("cliente-a"), "openai")


def test_conv_key_com_user_difere_do_sem_user():
    assert compute_conv_key(_body("cliente-a"), "openai") != \
        compute_conv_key(_body(), "openai")


def test_conv_key_anthropic_metadata_user_id():
    b = {"system": "sys fixo",
         "messages": [{"role": "user", "content": "primeira msg"}],
         "metadata": {"user_id": "cli-1"}}
    b2 = dict(b, metadata={"user_id": "cli-2"})
    assert compute_conv_key(b, "anthropic") != compute_conv_key(b2, "anthropic")


def test_conv_key_metadata_nao_dict_nao_crasha():
    # achado 8 do review: metadata truthy nao-dict ("tag", [], 1) tinha
    # que dar 500 — tem que tratar e seguir
    b = {"messages": [{"role": "user", "content": "oi"}], "metadata": "tag"}
    k1 = compute_conv_key(b, "anthropic")
    b2 = {"messages": [{"role": "user", "content": "oi"}], "metadata": []}
    k2 = compute_conv_key(b2, "anthropic")
    b3 = {"messages": [{"role": "user", "content": "oi"}]}
    k3 = compute_conv_key(b3, "anthropic")
    assert k1 == k2 == k3  # metadata lixo = sem user


def test_tool_choice_mode_matriz_protocolos():
    # achado 2 ALTA do review: isinstance(dict) tratava auto/none do
    # anthropic como required
    f = _tool_choice_mode
    # openai
    assert f(None, "openai") == "auto"
    assert f("required", "openai") == "required"
    assert f("none", "openai") == "none"
    assert f("auto", "openai") == "auto"
    assert f({"type": "function", "function": {"name": "x"}},
             "openai") == "required"
    assert f({"type": "custom"}, "openai") == "required"
    assert f({"type": "allowed_tools", "allowed_tools": {"mode": "required"}},
             "openai") == "required"
    assert f({"type": "allowed_tools", "allowed_tools": {"mode": "auto"}},
             "openai") == "auto"
    # anthropic (SEMPRE dict)
    assert f({"type": "auto"}, "anthropic") == "auto"
    assert f({"type": "any"}, "anthropic") == "required"
    assert f({"type": "tool", "name": "x"}, "anthropic") == "required"
    assert f({"type": "none"}, "anthropic") == "none"


def test_disciplina_regra_paralelismo():
    # gargalo provado em campo (e2e C1): modelo recusava paralelos em
    # 4/5 formulacoes — regra 6 manda emitir tudo no mesmo turno
    assert "MESMO turno" in AGENT_DISCIPLINE and "paralelo" in AGENT_DISCIPLINE


def test_nudge_delivery_conta_modos():
    _RESCUE["nudge_skip"] = _RESCUE["nudge_suffix"] = \
        _RESCUE["nudge_replace"] = 0
    m, _ = _nudge_delivery("texto igual", "texto igual")
    assert m == "skip" and _RESCUE["nudge_skip"] == 1
    m, emit = _nudge_delivery("texto igual", "texto igual + continuacao")
    assert m == "suffix" and emit == " + continuacao" \
        and _RESCUE["nudge_suffix"] == 1
    m, _ = _nudge_delivery("preambulo longo demais para o corte fuzzy",
                           "entregavel totalmente diferente")
    assert m == "replace" and _RESCUE["nudge_replace"] == 1
    m, emit = _nudge_delivery("", "entregavel limpo")
    assert m == "replace" and emit == "entregavel limpo" \
        and _RESCUE["nudge_replace"] == 2


def test_rescue_counter_reset_restaura_zero():
    _RESCUE["nudge_skip"] = 7
    assert _RESCUE["nudge_skip"] == 7
    _RESCUE["nudge_skip"] = 0


# ---------- S15: marcador de confabulacao residual (tool_choice=required) ----------

def test_required_fail_warning_marcadores():
    """Nudge 2/2 falhou e o modelo confabulou: o entregavel sai com
    marcador explicito — o cliente nunca deve confundir simulacao com
    resultado real (trunc 15/12: "servidor A: ok (exit 0)" virava
    resposta final)."""
    w = server.REQUIRED_FAIL_WARNING
    assert "tool_choice=required" in w
    assert "NENHUMA ferramenta foi chamada" in w
    assert "NÃO é resultado de execução real" in w
    assert "simulação" in w


def test_rescue_tc_sem_chamada_contador_existe():
    assert "tc_sem_chamada" in _RESCUE
    assert _RESCUE["tc_sem_chamada"] == 0


def test_tool_nudge_proibe_simulacao():
    """O nudge precisa proibir EXPLICITAMENTE a simulacao (teste da
    regra 6: 'faça a chamada que falta' sozinho nao bastava)."""
    t = server.TOOL_NUDGE
    assert "É PROIBIDO inventar ou simular" in t
    assert "tool_choice=required" in t


def test_env_pos_float_parse_seguro():
    # achado 5 do review: env invalida nao pode crashar o import nem
    # zerar o deadline
    import muse.client as mc
    f = mc._env_pos_float
    assert f("X_TEST_INEXISTENTE", 300.0) == 300.0
    import os
    cases = {"300s": 300.0, "abc": 300.0, "0": 300.0, "-5": 300.0,
             "nan": 300.0, "inf": 300.0, " 600 ": 600.0, "120.5": 120.5}
    for raw, esperado in cases.items():
        os.environ["X_TEST_PARSE"] = raw
        try:
            assert f("X_TEST_PARSE", 300.0) == esperado, raw
        finally:
            del os.environ["X_TEST_PARSE"]
