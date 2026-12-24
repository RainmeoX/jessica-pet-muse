"""Testes de regressão do ToolCallFilter, do _PREAMBLE_RE e do gatilho
de nudge de server.py.

Bug que motivou estes testes (14/12/2026): ToolCallFilter.feed() recebeu
um relatório INTEIRO (1315 chars) numa única chamada em mode="hold"; o
check ``MARKER in low`` varreu o texto todo e, como o relatório citava
"toolcall:" em qualquer posição, o filtro virou "suppress" -> feed()
devolveu "" E flush() devolveu "" -> perda total e silenciosa do
relatório. O fix: no caminho de entrega do nudge (run_chat_round), o
texto final NÃO passa mais pelo filtro. O teste (b) documenta o
comportamento perigoso do filtro para que ninguém o reintroduza ali.
"""

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from server import MARKER, ToolCallFilter, _PREAMBLE_RE  # noqa: E402


def _texto(prefixo: str, total: int, enchimento: str = "x") -> str:
    """Texto sintético com exatamente ``total`` chars, começando com prefixo."""
    assert len(prefixo) <= total
    return prefixo + enchimento * (total - len(prefixo))


def _deve_disparar_nudge(full: str) -> bool:
    """Réplica da expressão do gatilho em run_chat_round (server.py ~923):

        len(full) < 250 or (len(full) < 400 and _PREAMBLE_RE.search(full[:120]))

    (as condições ``not calls`` e ``not await _client_gone(request)`` são
    de contexto da rodada, não da expressão de tamanho/preâmbulo.)
    """
    return len(full) < 250 or (
        len(full) < 400 and bool(_PREAMBLE_RE.search(full[:120]))
    )


# ---------- _nudge_delivery (dedup contra texto ja streamado) ----------
#
# Bug 14/12: continuacao pos-tool streamou 171 chars (resposta final
# legitima), o gatilho por tamanho (<250) disparou o nudge, o TURN_NUDGE
# mandou o modelo REPETIR o resultado e a entrega emitia "\n\n" + best —
# o cliente SSE recebia a resposta 2x, identica, back to back.


def test_d_nudge_repetiu_texto_streamado_retorna_skip():
    from server import _nudge_delivery

    full = "Corrigido em calc.py: media(7, 8) -> 7.5"
    modo, emitir = _nudge_delivery(full, "  " + full + "  ")
    assert modo == "skip"
    assert emitir == ""


def test_e_nudge_estendeu_texto_streamado_retorna_sufixo():
    from server import _nudge_delivery

    full = "Corrigido: media(7, 8) = 7.5"
    best = full + "\n\nVerificado em calc.py."
    modo, emitir = _nudge_delivery(full, best)
    assert modo == "suffix"
    assert emitir == "\n\nVerificado em calc.py."


def test_f_nudge_conteudo_novo_retorna_replace_com_separador():
    from server import _nudge_delivery

    modo, emitir = _nudge_delivery("vou verificar...", "Resultado: 7.5")
    assert modo == "replace"
    assert emitir == "\n\nResultado: 7.5"


def test_g_full_vazio_retorna_replace_sem_separador():
    from server import _nudge_delivery

    modo, emitir = _nudge_delivery("", "Resultado: 7.5")
    assert modo == "replace"
    assert emitir == "Resultado: 7.5"  # nada streamado: sem "\n\n" na frente


def test_h_preambulo_reemitido_com_variacao_retorna_sufixo():
    # dogfood muse (s3): o nudge re-emitu o preambulo com pequena variacao
    # no inicio ("Claro! Vou ler...") e o cliente via o preambulo 2x
    from server import _nudge_delivery

    f = "Vou ler o calc.py e executar o teste da media(3,4) em paralelo."
    best = ("Claro! " + f + "\n\nResultado: media(3,4) = 3.5")
    modo, emitir = _nudge_delivery(f, best)
    assert modo == "suffix"
    assert emitir == "\n\nResultado: media(3,4) = 3.5"


def test_i_texto_curto_nao_cai_no_fuzzy():
    from server import _nudge_delivery

    # f curto (< 30 chars) ocorrendo no MEIO do best NAO pode cortar;
    # (se fosse prefixo, startswith ja teria coberto — caso legitimo)
    modo, emitir = _nudge_delivery(
        "Ok.", "Tudo certo. Ok, segue o relatorio: " + "x" * 50)
    assert modo == "replace"
    assert emitir.startswith("\n\n")


# ---------- ToolCallFilter ----------


def test_a_relatorio_normal_500_chars_uma_chamada_retorna_inteiro():
    texto = _texto("Relatório final: tudo certo. ", 500, "a")
    assert MARKER not in texto.lower()
    flt = ToolCallFilter()
    assert flt.feed(texto) == texto
    assert flt.mode == "pass"
    # em modo pass, os próximos chunks passam direto
    assert flt.feed("continuação") == "continuação"
    assert flt.flush() == ""


def test_b_toolcall_no_meio_suprime_tudo_feed_e_flush():
    # REGRESSÃO: é exatamente o comportamento que apagou o relatório de
    # 1315 chars. Se este teste um dia falhar porque o filtro ficou
    # "esperto", ótimo — mas até lá, o nudge NÃO pode usar o filtro.
    meio = " citando toolcall: no meio do relatório "
    texto = _texto("Relatório final detalhado. ", 600, "a") + meio
    texto = _texto(texto, 1315, "b")
    assert len(texto) == 1315
    assert MARKER in texto.lower()
    flt = ToolCallFilter()
    assert flt.feed(texto) == ""
    assert flt.mode == "suppress"
    assert flt.flush() == ""
    # e continua suprimindo qualquer chunk seguinte
    assert flt.feed("mais texto") == ""
    assert flt.flush() == ""


def test_c_streaming_incremental_hold_acumula_e_libera():
    # "t" ainda pode virar "toolcall:", então segura (hold); quando o
    # acumulado deixa de ser prefixo do marker, libera tudo de uma vez.
    flt = ToolCallFilter()
    assert flt.feed("t") == ""
    assert flt.mode == "hold"
    assert flt.feed("exto normal chegando") == "texto normal chegando"
    assert flt.mode == "pass"


def test_c2_preambulo_vou_nao_fica_em_hold():
    # Documenta o comportamento real: "Vou " não é prefixo de
    # "toolcall:", então o filtro NÃO segura — passa na primeira chamada.
    # (Quem segura preâmbulo é o gatilho de nudge, não o filtro.)
    flt = ToolCallFilter()
    assert flt.feed("Vou ") == "Vou "
    assert flt.mode == "pass"
    assert flt.feed("ler o arquivo") == "ler o arquivo"


def test_d_flush_em_hold_devolve_buffer_pendente():
    flt = ToolCallFilter()
    assert flt.feed("to") == ""  # ainda pode virar "toolcall:"
    assert flt.mode == "hold"
    assert flt.flush() == "to"  # texto curto não se perde no flush
    assert flt.flush() == ""  # buffer já drenado


def test_d2_flush_so_espacos_devolve_espacos():
    flt = ToolCallFilter()
    assert flt.feed("   ") == ""
    assert flt.flush() == "   "


# ---------- _PREAMBLE_RE ----------


@pytest.mark.parametrize(
    "texto",
    [
        "Vou ler o arquivo",
        "Lendo o proto.py",
        "Vou verificar os dispositivos",
    ],
)
def test_e_preamble_re_casa_anuncios(texto):
    assert _PREAMBLE_RE.search(texto[:120])


def test_e2_preamble_re_nao_casa_o_readme_veio():
    # Limitação real documentada: anúncio com abertura imprevisível não
    # casa a regex — é por isso que o gatilho base é tamanho (< 250),
    # e a regex só estende a faixa até 400 chars.
    assert not _PREAMBLE_RE.search("O README veio truncado"[:120])


@pytest.mark.parametrize(
    "texto",
    [
        "SENHA-SECRETA-ALFA-777",
        _texto("Relatório final: análise completa dos resultados. ", 500, "a"),
    ],
)
def test_f_preamble_re_nao_casa_resposta_legitima(texto):
    assert not _PREAMBLE_RE.search(texto[:120])


# ---------- gatilho do nudge ----------


def test_g1_full_vazio_dispara():
    assert _deve_disparar_nudge("") is True


def test_g2_resposta_curta_41_chars_dispara_falso_positivo_aceito():
    full = _texto("Resposta curta já entregue. ", 41)
    assert len(full) == 41
    # falso-positivo aceito: o TURN_NUDGE pede repetir o já entregue
    assert _deve_disparar_nudge(full) is True


def test_g3_preambulo_112_chars_dispara():
    full = _texto("Vou ler o arquivo e já retorno com o relatório. ", 112)
    assert len(full) == 112
    assert _deve_disparar_nudge(full) is True


def test_g4_relatorio_500_chars_nao_dispara():
    full = _texto("Relatório final: análise completa. ", 500, "a")
    assert len(full) == 500
    assert _deve_disparar_nudge(full) is False


def test_g5_300_chars_com_vou_ler_dispara_regex_estende():
    full = _texto("Vou ler o arquivo com calma e conferir cada trecho. ", 300)
    assert len(full) == 300
    assert _deve_disparar_nudge(full) is True


def test_g6_300_chars_sem_preambulo_nao_dispara():
    full = _texto("Relatório parcial com conteúdo de verdade. ", 300, "a")
    assert len(full) == 300
    assert _deve_disparar_nudge(full) is False


def test_g7_500_chars_com_vou_nao_dispara_regex_para_em_400():
    full = _texto("Vou entregar o relatório completo a seguir. ", 500, "a")
    assert len(full) == 500
    assert _deve_disparar_nudge(full) is False
