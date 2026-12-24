"""Testes unitários de muse/bridge.py (normalização + flatten + schema)."""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from muse.bridge import (  # noqa: E402
    anthropic_messages_to_norm,
    build_tool_map,
    commands_from_tools,
    flatten,
    last_user_images,
    openai_messages_to_norm,
    openai_schema_to_command,
    trailing_tool_results_openai,
    trailing_tool_results_anthropic,
)


# ---------- openai_messages_to_norm ----------

def test_openai_user_simples():
    norm = openai_messages_to_norm([{"role": "user", "content": "olá"}])
    assert norm == [{"role": "user", "text": "olá"}]


def test_openai_content_none():
    norm = openai_messages_to_norm([{"role": "assistant", "content": None}])
    assert norm == [{"role": "assistant", "text": ""}]


def test_openai_content_lista_texto_e_imagem_data_uri():
    norm = openai_messages_to_norm([{
        "role": "user",
        "content": [
            {"type": "text", "text": "veja isto"},
            {"type": "image_url",
             "image_url": {"url": "data:image/png;base64,iVBORw0KGgo="}},
        ],
    }])
    assert norm[0]["text"] == "veja isto\n[image attached: image/png]"
    assert norm[0]["images"] == [{
        "type": "image",
        "mime_type": "image/png",
        "data_base64": "iVBORw0KGgo=",
        "filename": "image_1.png",
    }]


def test_openai_assistant_tool_calls_multiplos():
    norm = openai_messages_to_norm([{
        "role": "assistant",
        "content": None,
        "tool_calls": [
            {"id": "call_1", "type": "function",
             "function": {"name": "read", "arguments": '{"path": "a.txt"}'}},
            {"id": "call_2", "type": "function",
             "function": {"name": "shell", "arguments": '{"command": "dir"}'}},
        ],
    }])
    assert norm[0]["tool_calls"] == [
        {"id": "call_1", "name": "read", "arguments": {"path": "a.txt"}},
        {"id": "call_2", "name": "shell", "arguments": {"command": "dir"}},
    ]


def test_openai_role_tool_com_tool_call_id():
    norm = openai_messages_to_norm([
        {"role": "tool", "tool_call_id": "call_9", "content": "resultado"},
    ])
    assert norm == [{"role": "tool", "text": "resultado",
                     "tool_call_id": "call_9"}]


# ---------- anthropic_messages_to_norm ----------

def test_anthropic_system_string():
    norm = anthropic_messages_to_norm("seja breve",
                                      [{"role": "user", "content": "oi"}])
    assert norm[0] == {"role": "system", "text": "seja breve"}
    assert norm[1] == {"role": "user", "text": "oi"}


def test_anthropic_system_lista_de_blocos():
    norm = anthropic_messages_to_norm(
        [{"type": "text", "text": "parte 1"},
         {"type": "text", "text": "parte 2"}],
        [{"role": "user", "content": "oi"}],
    )
    assert norm[0] == {"role": "system", "text": "parte 1\nparte 2"}


def test_anthropic_tool_result_is_error_sobrevive():
    norm = anthropic_messages_to_norm(None, [{
        "role": "user",
        "content": [{"type": "tool_result", "tool_use_id": "toolu_1",
                     "content": "falhou", "is_error": True}],
    }])
    assert norm[0]["tool_results"] == [
        {"tool_use_id": "toolu_1", "text": "falhou", "is_error": True},
    ]
    # E a flag também aparece no prompt achatado.
    assert "error=true" in flatten(norm)


def test_anthropic_content_null():
    norm = anthropic_messages_to_norm(None,
                                      [{"role": "user", "content": None}])
    assert norm == [{"role": "user", "text": ""}]


# ---------- flatten ----------

def test_flatten_preserva_ordem_dos_entries():
    norm = [
        {"role": "user", "text": "primeiro"},
        {"role": "assistant", "text": "segundo"},
        {"role": "user", "text": "terceiro"},
    ]
    out = flatten(norm)
    assert out.index("primeiro") < out.index("segundo") < out.index("terceiro")


def test_flatten_tool_map_injeta_rotulos():
    norm = [
        {"role": "assistant", "text": "",
         "tool_calls": [{"id": "call_1", "name": "read",
                         "arguments": {"path": "a.txt"}}]},
        {"role": "tool", "text": "conteúdo", "tool_call_id": "call_1"},
    ]
    out = flatten(norm, tools_by_id=build_tool_map(norm))
    assert "[tool result for read]" in out
    assert "conteúdo" in out


def test_flatten_max_chars_trunca_mantendo_system_e_recentes():
    system_text = "INSTRUÇÃO DO SISTEMA " + "S" * 1000
    norm = [{"role": "system", "text": system_text}]
    # Histórico gigante: > 500k chars no corpo.
    for i in range(60):
        norm.append({"role": "user", "text": f"antiga-{i} " + "x" * 10_000})
    norm.append({"role": "user", "text": "MENSAGEM-RECENTE-FINAL"})
    out = flatten(norm, max_chars=500_000)
    # Bloco [system instructions] inteiro, sem corte.
    assert system_text in out
    assert out.startswith("[system instructions]")
    # Entrada recente preservada; as mais antigas foram descartadas.
    assert "MENSAGEM-RECENTE-FINAL" in out
    assert "antiga-0 " not in out
    # Corpo respeita o teto (system fica fora da conta do max_chars).
    body = out.split("\n\n", 1)[1]
    assert len(body) <= 500_000


def test_flatten_tool_result_orfao_ganha_rotulo_com_id():
    norm = [{"role": "tool", "text": "órfão", "tool_call_id": "call_zzz"}]
    out = flatten(norm, tools_by_id={})
    assert "[tool result for id=call_zzz]" in out
    assert "órfão" in out


# ---------- openai_schema_to_command ----------

def test_schema_type_lista_integer_null_normaliza():
    cmd = openai_schema_to_command({
        "name": "f", "description": "faz algo",
        "parameters": {
            "type": "object",
            "properties": {"n": {"type": ["integer", "null"],
                                 "description": "um número"}},
            "required": ["n"],
        },
    })
    # integer -> código 2 no _TYPE_MAP; e o doc do argumento diz "integer".
    assert cmd["required"]["n"]["type"] == 2
    assert "- n (integer, required): um número" in cmd["description"]


def test_schema_anyof_resolve_primeiro_subschema():
    cmd = openai_schema_to_command({
        "name": "f", "description": "d",
        "parameters": {
            "type": "object",
            "properties": {"v": {"anyOf": [{"type": "boolean"},
                                            {"type": "string"}]}},
        },
    })
    assert cmd["optional"]["v"]["type"] == 4  # boolean
    assert "- v (boolean, optional)" in cmd["description"]


def test_schema_ref_defs_local_resolve():
    cmd = openai_schema_to_command({
        "name": "f", "description": "d",
        "parameters": {
            "type": "object",
            "$defs": {"Contagem": {"type": "integer",
                                   "description": "quantidade"}},
            "properties": {"q": {"$ref": "#/$defs/Contagem"}},
            "required": ["q"],
        },
    })
    assert cmd["required"]["q"]["type"] == 2  # integer via $ref
    assert cmd["required"]["q"]["description"] == "quantidade"


def test_schema_ref_recursivo_nao_estoura():
    # $ref apontando pra si mesmo: profundidade limitada, sem RecursionError.
    cmd = openai_schema_to_command({
        "name": "f", "description": "d",
        "parameters": {
            "type": "object",
            "$defs": {"Loop": {"$ref": "#/$defs/Loop"}},
            "properties": {"x": {"$ref": "#/$defs/Loop"}},
        },
    })
    assert "x" in cmd["optional"]


def test_schema_vazio_vira_default_sem_excecao():
    cmd = openai_schema_to_command({"name": "f"})
    assert cmd["description"] == "(no description)"
    assert cmd["required"] == {}
    assert cmd["optional"] == {}
    # Propriedade com spec vazio cai no default string (código 1).
    cmd2 = openai_schema_to_command({
        "name": "g", "description": "d",
        "parameters": {"type": "object", "properties": {"s": {}}},
    })
    assert cmd2["optional"]["s"]["type"] == 1


# ---------- trailing_tool_results_openai ----------

def test_trailing_tool_results_extrai_do_fim_na_ordem_original():
    messages = [
        {"role": "user", "content": "oi"},
        {"role": "assistant", "content": None},
        {"role": "tool", "tool_call_id": "call_1", "content": "r1"},
        {"role": "tool", "tool_call_id": "call_2", "content": "r2"},
    ]
    # Varre de trás pra frente e re-inverte: ordem cronológica preservada.
    assert trailing_tool_results_openai(messages) == [
        {"id": "call_1", "text": "r1"},
        {"id": "call_2", "text": "r2"},
    ]


def test_trailing_tool_results_para_no_primeiro_nao_tool():
    messages = [
        {"role": "tool", "tool_call_id": "call_0", "content": "velho"},
        {"role": "user", "content": "nova pergunta"},
    ]
    assert trailing_tool_results_openai(messages) == []


def test_openai_pula_mensagem_sintetica_depois_dos_results():
    # bug 14/12 (node_invoke_timeout): harness injeta system-reminder DEPOIS
    # dos role=tool; quebrar a busca neles descartava o resultado
    messages = [
        {"role": "user", "content": "oi"},
        {"role": "tool", "tool_call_id": "call_1", "content": "r1"},
        {"role": "user", "content": "<system-reminder>lembrete sintetico</system-reminder>"},
    ]
    assert trailing_tool_results_openai(messages) == [
        {"id": "call_1", "text": "r1"},
    ]


def test_openai_nao_pula_fala_real_do_usuario():
    # fala real DEPOIS dos tool results = novo turno: results sao velhos
    messages = [
        {"role": "tool", "tool_call_id": "call_1", "content": "r1"},
        {"role": "user", "content": "e agora?"},
    ]
    assert trailing_tool_results_openai(messages) == []


def test_anthropic_extrai_com_blocos_text_misturados():
    # bug 14/12: all(tool_result) descartava tudo quando o harness anexava
    # um bloco text (system-reminder) junto do tool_result
    messages = [
        {"role": "user", "content": [
            {"type": "tool_result", "tool_use_id": "tu_1", "content": "r1"},
            {"type": "text", "text": "<system-reminder>nota</system-reminder>"},
        ]},
    ]
    assert trailing_tool_results_anthropic(messages) == [
        {"id": "tu_1", "text": "r1"},
    ]


def test_anthropic_pula_user_sintetica_e_acha_results_anteriores():
    messages = [
        {"role": "user", "content": [
            {"type": "tool_result", "tool_use_id": "tu_1", "content": "r1"},
        ]},
        {"role": "user", "content": [
            {"type": "text", "text": "<system-update>nota</system-update>"},
        ]},
    ]
    assert trailing_tool_results_anthropic(messages) == [
        {"id": "tu_1", "text": "r1"},
    ]


def test_anthropic_para_em_fala_real_sem_tool_result():
    messages = [
        {"role": "user", "content": [
            {"type": "tool_result", "tool_use_id": "tu_0", "content": "velho"},
        ]},
        {"role": "user", "content": [{"type": "text", "text": "nova pergunta"}]},
    ]
    assert trailing_tool_results_anthropic(messages) == []


# ---------- hotfix review fa33ca2 ----------

def test_openai_nao_atravessa_assistant_com_tool_calls():
    # review fa33ca2 1A: assistant com content=None (todo tool-call chain)
    # era pulado como "sintetico" e puxava tool results de turnos ANTERIORES
    messages = [
        {"role": "user", "content": "pergunta antiga"},
        {"role": "assistant", "content": None,
         "tool_calls": [{"id": "call_antigo", "function": {"name": "f"}}]},
        {"role": "tool", "tool_call_id": "call_antigo", "content": "velho"},
        {"role": "assistant", "content": None,
         "tool_calls": [{"id": "call_novo", "function": {"name": "f"}}]},
        {"role": "tool", "tool_call_id": "call_novo", "content": "novo"},
    ]
    assert trailing_tool_results_openai(messages) == [
        {"id": "call_novo", "text": "novo"},
    ]


def test_openai_assistant_com_texto_para_a_busca():
    messages = [
        {"role": "tool", "tool_call_id": "call_1", "content": "r1"},
        {"role": "assistant", "content": "texto real"},
    ]
    assert trailing_tool_results_openai(messages) == []


def test_marker_com_atributo_xml_e_sintetico():
    # review fa33ca2 1B: o harness injeta <background-result kind="...">
    # com atributos — startswith("<background-result>") dava False
    from muse.bridge import _synthetic_message
    assert _synthetic_message(
        {"role": "user", "content": '<background-result kind="subagent">x</background-result>'})
    assert _synthetic_message(
        {"role": "user", "content": "<system-reminder >com espaco</system-reminder>"})


def test_anthropic_user_sintetica_com_content_str_e_pulada():
    # review fa33ca2 1B: content str em user anthropic quebrava o loop
    messages = [
        {"role": "user", "content": [
            {"type": "tool_result", "tool_use_id": "tu_1", "content": "r1"},
        ]},
        {"role": "user", "content": "<system-reminder>nota</system-reminder>"},
    ]
    assert trailing_tool_results_anthropic(messages) == [
        {"id": "tu_1", "text": "r1"},
    ]


def test_anthropic_fala_real_misturada_nao_extrai_nem_descarta():
    # review fa33ca2 1C: tool_result + texto REAL na mesma mensagem —
    # extrair e descartar a fala silenciosamente seria pior que achatamento
    messages = [
        {"role": "user", "content": [
            {"type": "tool_result", "tool_use_id": "tu_1", "content": "r1"},
            {"type": "text", "text": "pare e faca outra coisa"},
        ]},
    ]
    assert trailing_tool_results_anthropic(messages) == []


def test_synthetic_message_edge_types():
    # review fa33ca2 1D: None sintetico; tool_calls nunca; tipos atipicos
    from muse.bridge import _synthetic_message
    assert _synthetic_message({"role": "user", "content": None})
    assert not _synthetic_message({"role": "user", "content": 123})
    assert not _synthetic_message(
        {"role": "assistant", "tool_calls": [{"id": "x"}], "content": None})
    assert _synthetic_message({"role": "user", "content": []})
    assert not _synthetic_message({"role": "user", "content": {}})


# ---------- last_user_images ----------

def test_last_user_images_so_da_ultima_mensagem():
    img_antiga = {"type": "image", "mime_type": "image/png",
                  "data_base64": "AAA", "filename": "image_1.png"}
    img_nova = {"type": "image", "mime_type": "image/jpeg",
                "data_base64": "BBB", "filename": "image_1.jpg"}
    norm = [
        {"role": "user", "text": "antes", "images": [img_antiga]},
        {"role": "assistant", "text": "ok"},
        {"role": "user", "text": "agora", "images": [img_nova]},
    ]
    assert last_user_images(norm) == [img_nova]


def test_last_user_images_vazio_quando_ultima_nao_e_user():
    img = {"type": "image", "mime_type": "image/png",
           "data_base64": "AAA", "filename": "image_1.png"}
    norm = [
        {"role": "user", "text": "oi", "images": [img]},
        {"role": "assistant", "text": "resposta"},
    ]
    assert last_user_images(norm) == []
    assert last_user_images([]) == []


# ---------- commands_from_tools / build_tool_map ----------

def test_commands_from_tools_e_build_tool_map_consistentes():
    tools = [
        {"name": "read", "description": "lê arquivo",
         "parameters": {"type": "object",
                        "properties": {"path": {"type": "string"}},
                        "required": ["path"]}},
        {"name": "shell", "description": "roda comando",
         "parameters": {"type": "object",
                        "properties": {"command": {"type": "string"}},
                        "required": ["command"]}},
    ]
    commands = commands_from_tools(tools)
    assert set(commands) == {"read", "shell"}
    assert "path" in commands["read"]["required"]
    assert "command" in commands["shell"]["required"]

    norm = [{"role": "assistant", "text": "", "tool_calls": [
        {"id": "call_1", "name": "read", "arguments": {}},
        {"id": "call_2", "name": "shell", "arguments": {}},
    ]}]
    tool_map = build_tool_map(norm)
    assert tool_map == {"call_1": "read", "call_2": "shell"}
    # Todo nome no tool_map existe como comando gerado.
    assert set(tool_map.values()) <= set(commands)
