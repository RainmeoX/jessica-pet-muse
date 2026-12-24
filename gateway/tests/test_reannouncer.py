# -*- coding: utf-8 -*-
"""Supressao de re-anuncio na continuacao (dogfood trunc, B1).

O modelo repete na continuacao a mesma abertura streamada no turno do
invoke (pre_text) — o cliente via o preambulo 2x. O _reannouncer consome
o texto enquanto casa literalmente com pre_text; divergiu, restaura.
"""
from server import _reannouncer

PRE = "Vou buscar o conteúdo atual do calc.py e o histórico dele para montar a análise completa."


def test_reanuncio_exato_multichunk_todo_suprimido():
    r = _reannouncer(PRE)
    # o mesmo texto em 3 chunks: nada deve chegar ao cliente
    assert r(PRE[:30]) == ""
    assert r(PRE[30:70]) == ""
    assert r(PRE[70:]) == ""
    # corpo novo depois: passa normal
    assert r("\n\nRelatório completo.") == "\n\nRelatório completo."


def test_reanuncio_com_corpo_no_mesmo_chunk():
    r = _reannouncer(PRE)
    resto = r(PRE + "\n\n## Análise\nO arquivo tem 4 funções.")
    assert resto == "\n\n## Análise\nO arquivo tem 4 funções."


def test_texto_diferente_desde_o_inicio_nao_suprime():
    r = _reannouncer(PRE)
    assert r("Começando de outra forma: ") == "Começando de outra forma: "


def test_divergencia_no_meio_do_chunk_restaura():
    r = _reannouncer(PRE)
    # primeiros 30 chars casam, depois diverge
    vis = PRE[:30] + "DIVERGIU AQUI"
    assert r(vis) == vis  # restaura tudo, char a char


def test_sem_pre_text_passthrough():
    r = _reannouncer("")
    assert r("qualquer coisa") == "qualquer coisa"


def test_pre_text_maior_que_400_desativa_supressao():
    # achado 11 do review: pre_text > 400 nao e preambulo — suprimir
    # cortaria o re-anuncio no meio da frase; desativa
    pre = "A" * 500
    r = _reannouncer(pre)
    assert r("A" * 100) == "A" * 100
    assert r("texto normal") == "texto normal"


def test_reanuncio_e_depois_nada_mais_e_consumido():
    r = _reannouncer(PRE)
    assert r(PRE) == ""
    # apos divergir (completou o prefixo), NADA mais e suprimido
    assert r(PRE) == PRE  # repetiu de novo: emite (e fala do corpo)


# ---------- gatilho do resgate (_deve_nudge) ----------

def test_deve_nudge_interrupted_resgate_sempre():
    from server import _deve_nudge
    # corte no meio de texto LONGO (>400 chars): resgata mesmo assim
    assert _deve_nudge("x" * 5000, None, "interrupted") is True
    # corte com resposta vazia: resgata
    assert _deve_nudge("", None, "interrupted") is True


def test_deve_nudge_completed_regras_antigas():
    from server import _deve_nudge
    # texto curto: resgata (falso-sucesso)
    assert _deve_nudge("ok", None, "completed") is True
    # preambulo ate 400 chars: resgata
    assert _deve_nudge("vou verificar os arquivos agora " * 8, None,
                       "completed") is True
    # texto longo sem preambulo: NAO resgata (resposta legitima)
    assert _deve_nudge("x" * 5000, None, "completed") is False


def test_deve_nudge_com_calls_nao_resgata():
    from server import _deve_nudge
    # turno virou tool_call: resposta final ainda nao existe
    assert _deve_nudge("", [{"id": "x"}], "interrupted") is False
    assert _deve_nudge("ok", [{"id": "x"}], "completed") is False
