"""Isolamento de estado da suite (resiliencia 16/12).

O store de previous_response_id e o journal de turnos sao persistentes
por design: sem isto, rodar pytest na maquina do operador apagaria/
poluiria o estado REAL do gateway em producao (previous ids vivos,
journal da execucao atual). Testes que exercitam journal/store de
verdade injetam tmp_path explicitamente.
"""

import os
import tempfile
from pathlib import Path

os.environ.setdefault("MUSE_TURNS_JOURNAL", "off")
os.environ.setdefault(
    "MUSE_RESPONSES_DB",
    str(Path(tempfile.mkdtemp(prefix="muse-gateway-tests-"))
        / "responses_store.db"))
