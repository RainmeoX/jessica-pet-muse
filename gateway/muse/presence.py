"""Presenca persistente read-only ("gateway pareado") — spec v1.

Conexao dedicada FORA do pool, registrada com 5 comandos somente-leitura,
para conversas no muse.ai (sem passar pelo gateway) lerem arquivos do
PC via client.invoke. A fronteira de seguranca e o executor: allowlist de
raizes + denylist de segredos + caps + rate-limit. NUNCA registrar
shell/write/edit nesta conexao — qualquer conversa da conta alcanca estes
comandos 24/7 enquanto MUSE_PRESENCE estiver ligado.
"""

from __future__ import annotations

import asyncio
import json
import os
import random
import time
import uuid
import zipfile
from collections import deque
from pathlib import Path

# Caps da spec: resposta de leitura e membro de zip <= 256 KB; zip inteiro
# descomprimido <= 64 MB (anti zip-bomb, checado ANTES de descomprimir).
MAX_READ_BYTES = 256 * 1024
MAX_ZIP_TOTAL_BYTES = 64 * 1024 * 1024
MAX_ZIP_MEMBERS = 500
MAX_DIR_ENTRIES = 500
MAX_RATIO = 100  # compressao > 100x num membro = suspeito, rejeita o zip
RATE_LIMIT_PER_MIN = 30
INVOKE_TIMEOUT_MS = 10000  # nao o default de 300s do registro do pool
DISPLAY_NAME = "muse-gateway-presence"  # sem #N: nao e slot do pool

# Contadores expostos no /healthz (server le este dict).
PRESENCE_STATS = {"presence_invokes": 0, "presence_denied": 0}

# Denylist por nome, em qualquer nivel do path (spec). Comparacao em
# minusculas e sem ponto/espaco final (o Windows normaliza ".env." e
# ".env " para ".env" ao abrir — sem isso a denylist seria furavel).
_DENIED_NAMES = {
    ".env", "gateway-api-key.txt", "gateway-nodes.json",
    "presence-node.json", ".ssh", ".git-credentials",
    "chrome", "edge", "firefox",  # dirs de perfil de browser
}
_DENIED_PREFIXES = ("cookies", "id_rsa", ".env.")


class PresenceDenied(Exception):
    """Invoke recusado pela contencao (fora da raiz, denylist, cap,
    rate-limit). A mensagem vai no invoke-result: o modelo ve o motivo
    e se corrige, em vez de esperar o timeout do backend."""


class PresenceError(Exception):
    """Erro operacional (arquivo nao existe, zip invalido, parametro
    errado) — tambem vira {ok: false, error: ...}, sem derrubar o loop."""


def presence_enabled(env: dict | None = None) -> bool:
    """Kill-switch: MUSE_PRESENCE ausente/0 = feature 100% off."""
    raw = ((env if env is not None else os.environ)
           .get("MUSE_PRESENCE") or "").strip().lower()
    return raw in ("1", "true", "yes", "on")


def roots_from_env(env: dict | None = None) -> list[Path]:
    """Raizes permitidas: MUSE_PRESENCE_ROOTS separadas por ';'.

    Default: ~/Downloads (no PC do operador, C:\\Users\\andrey\\Downloads).
    Raiz inexistente nao e criada: resolve_path simplesmente nao casa
    nada dentro dela e o invoke recebe erro — fail-closed.
    """
    raw = ((env if env is not None else os.environ)
           .get("MUSE_PRESENCE_ROOTS") or "").strip()
    if not raw:
        return [Path.home() / "Downloads"]
    return [Path(p.strip()) for p in raw.split(";") if p.strip()]


def load_or_create_node_id(path: str | Path) -> str:
    """node_id proprio da presenca, persistido em presence-node.json.

    Persistir evita acumular devices na conta a cada restart; deletar o
    arquivo + reiniciar = node novo (des-registra o antigo na pratica).
    Arquivo corrompido/sem UUID valido gera um novo em vez de crashar o
    startup — presenca e opcional, nao pode derrubar o gateway.
    """
    p = Path(path)
    try:
        node_id = json.loads(p.read_text(encoding="utf-8"))["node_id"]
        return str(uuid.UUID(str(node_id)))
    except Exception:
        pass
    node_id = str(uuid.uuid4())
    tmp = p.with_name(f"{p.name}.{uuid.uuid4().hex[:8]}.tmp")
    try:
        tmp.write_text(json.dumps({"node_id": node_id}, indent=2),
                       encoding="utf-8")
        os.replace(tmp, p)
    except OSError as e:
        print(f"[presence] nao consegui persistir {p}: {e!r}", flush=True)
        try:
            tmp.unlink()
        except OSError:
            pass
    return node_id


# ---------- contencao (funcoes puras) ----------

def _norm_part(part: str) -> str:
    return part.strip().rstrip(". ").lower()


def check_denied(path: str | Path) -> bool:
    """True se algum componente do path esta na denylist de segredos.

    Vale para path de disco e para nome de membro de zip (separadores
    '/' e '\\' tratados igual). E a segunda camada: a allowlist de
    raizes ja limita o alcance, a denylist protege segredo que o
    operador tenha deixado dentro de uma raiz permitida.
    """
    parts = str(path).replace("\\", "/").split("/")
    for part in parts:
        name = _norm_part(part)
        if not name or name in (".", ".."):
            continue
        if name in _DENIED_NAMES or name.startswith(_DENIED_PREFIXES):
            return True
    return False


def resolve_path(raw, roots: list[Path]) -> Path:
    """Resolve `raw` e exige o alvo DENTRO de uma raiz permitida.

    Rejeita UNC/device path, '..' que escape, symlink/junction que
    aponte para fora (realpath resolve antes de comparar) e qualquer
    absoluto fora das raizes. Path relativo e resolvido contra a
    primeira raiz (o modelo costuma mandar so o nome do arquivo).
    Nao expande %VAR% nem ~: expansao e superficie de escape.
    """
    if not isinstance(raw, str) or not raw.strip() or "\x00" in raw:
        raise PresenceDenied("path invalido")
    text = raw.strip()
    if text.startswith(("\\\\", "//")):
        raise PresenceDenied("path UNC nao permitido")
    # Alternate data stream ("arquivo.txt:segredo") le conteudo que o
    # nome nao mostra; ':' so e legitimo no drive ("C:").
    for part in text.replace("\\", "/").split("/"):
        if ":" in part and not (len(part) == 2 and part[1] == ":"
                                and part[0].isalpha()):
            raise PresenceDenied("path com ':' nao permitido")
    if check_denied(text):
        raise PresenceDenied("path na denylist de segredos")
    if not roots:
        raise PresenceDenied("nenhuma raiz permitida configurada")
    candidate = Path(text)
    if not candidate.is_absolute():
        candidate = Path(roots[0]) / candidate
    target = Path(os.path.realpath(candidate))
    # Denylist de novo no alvo resolvido: symlink com nome inocente
    # apontando para .env dentro da raiz tambem e recusado.
    if check_denied(target):
        raise PresenceDenied("path na denylist de segredos")
    for root in roots:
        root_real = Path(os.path.realpath(root))
        if target == root_real or target.is_relative_to(root_real):
            return target
    raise PresenceDenied("path fora das raizes permitidas")


def _cap_limit(limit, max_bytes: int) -> int:
    """limit do invoke, limitado ao cap. Invalido = erro, nao chute."""
    if limit is None:
        return max_bytes
    if isinstance(limit, bool) or not isinstance(limit, int) or limit <= 0:
        raise PresenceError("limit deve ser inteiro positivo")
    return min(limit, max_bytes)


def _cap_offset(offset) -> int:
    if offset is None:
        return 0
    if isinstance(offset, bool) or not isinstance(offset, int) or offset < 0:
        raise PresenceError("offset deve ser inteiro >= 0")
    return offset


def read_text_capped(path: Path, offset=None, limit=None,
                     max_bytes: int = MAX_READ_BYTES) -> dict:
    """Le no maximo `limit` bytes (<= cap) a partir de `offset` (bytes).

    offset/limit em BYTES, nao chars: o cap da spec e de bytes e o
    next_offset precisa ser exato para paginar sem reler nem pular.
    Decodifica utf-8 com replace — arquivo binario nao crasha, so vem
    com U+FFFD (read_file binario cru nao entra no set, de proposito).
    """
    off = _cap_offset(offset)
    lim = _cap_limit(limit, max_bytes)
    try:
        size = path.stat().st_size
        with open(path, "rb") as f:
            f.seek(off)
            data = f.read(lim + 1)  # +1 so para saber se truncou
    except FileNotFoundError:
        raise PresenceError("arquivo nao encontrado")
    except IsADirectoryError:
        raise PresenceError("path e um diretorio, nao arquivo")
    except OSError as e:
        raise PresenceError(f"nao consegui ler: {e.strerror or e}")
    truncated = len(data) > lim
    data = data[:lim]
    return {
        "path": str(path), "size": size, "offset": off,
        "bytes_read": len(data), "truncated": truncated,
        "next_offset": off + len(data) if truncated else None,
        "text": data.decode("utf-8", "replace"),
    }


def _zip_infos(zf: zipfile.ZipFile,
               max_total: int = MAX_ZIP_TOTAL_BYTES) -> list:
    """Valida o zip ANTES de descomprimir qualquer membro.

    Soma dos tamanhos declarados > cap ou ratio > 100x em algum membro
    = zip-bomb suspeito, rejeita inteiro. O header pode mentir, por
    isso a leitura do membro tambem e capped em streaming — esta
    checagem e a barreira barata, nao a unica.
    """
    infos = zf.infolist()
    total = sum(i.file_size for i in infos)
    if total > max_total:
        raise PresenceDenied(
            f"zip descomprimido excede {max_total} bytes (anti zip-bomb)")
    for i in infos:
        if i.compress_size > 0 and i.file_size / i.compress_size > MAX_RATIO:
            raise PresenceDenied(
                "zip com ratio de compressao suspeito (anti zip-bomb)")
    return infos


def _open_zip(path: Path) -> zipfile.ZipFile:
    try:
        return zipfile.ZipFile(path)
    except FileNotFoundError:
        raise PresenceError("arquivo nao encontrado")
    except (zipfile.BadZipFile, IsADirectoryError, OSError) as e:
        raise PresenceError(f"zip invalido: {e}")


def zip_list_capped(path: Path, max_members: int = MAX_ZIP_MEMBERS,
                    max_total: int = MAX_ZIP_TOTAL_BYTES) -> dict:
    """Lista membros (nome, tamanhos) sem extrair nada para disco.

    Membro na denylist e omitido da lista (nem o nome vaza); lista
    truncada em max_members com flag, nao erro — zip grande legitimo
    ainda rende leitura parcial.
    """
    with _open_zip(path) as zf:
        infos = _zip_infos(zf, max_total)
        visible = [i for i in infos if not check_denied(i.filename)]
        members = [{
            "name": i.filename,
            "size": i.file_size,
            "compressed_size": i.compress_size,
            "is_dir": i.is_dir(),
        } for i in visible[:max_members]]
        return {
            "path": str(path), "members": members,
            "total_members": len(visible),
            "truncated": len(visible) > max_members,
        }


def zip_read_text_capped(path: Path, member, limit=None,
                         max_bytes: int = MAX_READ_BYTES,
                         max_total: int = MAX_ZIP_TOTAL_BYTES) -> dict:
    """Le um membro texto em memoria, capped, NUNCA extrai para disco.

    Member e nome exato dentro do zip (o que zip_list devolveu); nome
    com '../' nao escapa porque nada e escrito — e a denylist ainda
    barra membro-segredo. Leitura em streaming com teto: header que
    declara tamanho pequeno e entrega mais nao fura o cap.
    """
    if not isinstance(member, str) or not member:
        raise PresenceError("member invalido")
    if check_denied(member):
        raise PresenceDenied("membro na denylist de segredos")
    lim = _cap_limit(limit, max_bytes)
    with _open_zip(path) as zf:
        infos = _zip_infos(zf, max_total)
        info = next((i for i in infos if i.filename == member), None)
        if info is None:
            raise PresenceError("membro nao encontrado no zip")
        if info.is_dir():
            raise PresenceError("membro e um diretorio")
        try:
            with zf.open(info) as f:
                data = f.read(lim + 1)
        except RuntimeError as e:  # ex.: zip com senha
            raise PresenceError(f"nao consegui ler o membro: {e}")
        except (zipfile.BadZipFile, OSError) as e:
            raise PresenceError(f"zip invalido: {e}")
    truncated = len(data) > lim
    data = data[:lim]
    return {
        "path": str(path), "member": member, "size": info.file_size,
        "bytes_read": len(data), "truncated": truncated,
        "text": data.decode("utf-8", "replace"),
    }


# ---------- set de comandos (registro) ----------

def _arg(typ: int, description: str) -> dict:
    # Formato do device_commands (bridge.openai_schema_to_command):
    # type 1=string, 2=integer; enum_values sempre presente.
    return {"type": typ, "description": description, "enum_values": []}


def build_commands(roots: list[Path]) -> dict:
    """Set read-only para register_device_commands, timeout curto.

    As raizes vao na descricao: e o principal texto que o modelo le, e
    sem elas ele chutaria paths fora da allowlist e tomaria denied.
    """
    roots_txt = "; ".join(str(r) for r in roots)
    base = (f"Somente leitura, apenas dentro de: {roots_txt}. "
            "Path relativo resolve contra a primeira raiz.")
    path_arg = _arg(1, "Caminho absoluto dentro de uma raiz permitida, "
                       "ou relativo a primeira raiz.")
    return {
        "list_dir": {
            "description": f"Lista entradas de um diretorio. {base}",
            "required": {"path": path_arg}, "optional": {},
            "timeout_ms": INVOKE_TIMEOUT_MS,
        },
        "stat": {
            "description": f"Metadados de arquivo/diretorio. {base}",
            "required": {"path": path_arg}, "optional": {},
            "timeout_ms": INVOKE_TIMEOUT_MS,
        },
        "read_text": {
            "description": (f"Le texto de um arquivo (max "
                            f"{MAX_READ_BYTES} bytes por resposta; "
                            f"offset/limit em bytes para paginar). {base}"),
            "required": {"path": path_arg},
            "optional": {
                "offset": _arg(2, "Offset em bytes (default 0)."),
                "limit": _arg(2, "Maximo de bytes (default/cap "
                                 f"{MAX_READ_BYTES})."),
            },
            "timeout_ms": INVOKE_TIMEOUT_MS,
        },
        "zip_list": {
            "description": (f"Lista membros de um .zip sem extrair "
                            f"(max {MAX_ZIP_MEMBERS}). {base}"),
            "required": {"path": path_arg}, "optional": {},
            "timeout_ms": INVOKE_TIMEOUT_MS,
        },
        "zip_read_text": {
            "description": (f"Le um membro texto de um .zip em memoria "
                            f"(max {MAX_READ_BYTES} bytes). {base}"),
            "required": {
                "path": path_arg,
                "member": _arg(1, "Nome exato do membro (via zip_list)."),
            },
            "optional": {
                "limit": _arg(2, "Maximo de bytes (default/cap "
                                 f"{MAX_READ_BYTES})."),
            },
            "timeout_ms": INVOKE_TIMEOUT_MS,
        },
    }


# ---------- executor ----------

class PresenceExecutor:
    """Executa os 5 comandos com contencao, rate-limit e auditoria.

    Sincrono de proposito (funcoes puras testaveis sem event loop); o
    dispatcher chama via asyncio.to_thread para leitura de zip nao
    travar o loop do gateway. execute() nunca levanta: todo resultado
    e {ok: true, ...} ou {ok: false, error: motivo curto}.
    """

    def __init__(self, roots: list[Path] | None = None,
                 stats: dict | None = None,
                 rate_limit: int = RATE_LIMIT_PER_MIN,
                 clock=time.monotonic):
        self.roots = list(roots) if roots is not None else roots_from_env()
        self.stats = stats if stats is not None else PRESENCE_STATS
        self.rate_limit = rate_limit
        self._clock = clock
        self._window: deque = deque()  # timestamps p/ janela deslizante

    def _check_rate(self) -> None:
        now = self._clock()
        while self._window and now - self._window[0] >= 60.0:
            self._window.popleft()
        if len(self._window) >= self.rate_limit:
            raise PresenceDenied("rate_limited")
        self._window.append(now)

    def execute(self, command: str, params) -> dict:
        self.stats["presence_invokes"] += 1
        path_txt = ""
        try:
            if not isinstance(params, dict):
                raise PresenceError("parametros invalidos")
            path_txt = str(params.get("path") or "")
            self._check_rate()
            result = self._dispatch(command, params)
        except PresenceDenied as e:
            self.stats["presence_denied"] += 1
            print(f"[presence] denied cmd={command} path={path_txt!r} "
                  f"erro={e}", flush=True)
            return {"ok": False, "error": str(e)}
        except PresenceError as e:
            print(f"[presence] cmd={command} path={path_txt!r} "
                  f"erro={e}", flush=True)
            return {"ok": False, "error": str(e)}
        except Exception as e:  # executor nao pode derrubar o dispatcher
            print(f"[presence] cmd={command} path={path_txt!r} "
                  f"erro inesperado: {e!r}", flush=True)
            return {"ok": False, "error": "erro interno ao executar"}
        nbytes = len(json.dumps(result, ensure_ascii=False).encode())
        print(f"[presence] cmd={command} path={path_txt!r} ok "
              f"bytes={nbytes}", flush=True)
        return {"ok": True, **result}

    def _dispatch(self, command: str, params: dict) -> dict:
        if command not in ("list_dir", "stat", "read_text",
                           "zip_list", "zip_read_text"):
            raise PresenceError(f"comando desconhecido: {command}")
        target = resolve_path(params.get("path"), self.roots)
        if command == "list_dir":
            return self._list_dir(target)
        if command == "stat":
            return self._stat(target)
        if command == "read_text":
            return read_text_capped(target, params.get("offset"),
                                    params.get("limit"))
        if command == "zip_list":
            return zip_list_capped(target)
        return zip_read_text_capped(target, params.get("member"),
                                    params.get("limit"))

    @staticmethod
    def _entry_type(p: Path) -> str:
        if p.is_symlink():
            return "symlink"
        return "dir" if p.is_dir() else "file"

    def _list_dir(self, target: Path) -> dict:
        if not target.exists():
            raise PresenceError("diretorio nao encontrado")
        if not target.is_dir():
            raise PresenceError("path nao e um diretorio")
        try:
            children = sorted(target.iterdir(),
                              key=lambda p: p.name.lower())
        except OSError as e:
            raise PresenceError(f"nao consegui listar: {e.strerror or e}")
        entries = []
        truncated = False
        for child in children:
            if check_denied(child.name):
                continue  # nem o nome do segredo vaza na listagem
            if len(entries) >= MAX_DIR_ENTRIES:
                truncated = True
                break
            try:
                st = child.lstat()  # lstat: nao segue symlink p/ fora
            except OSError:
                continue
            entries.append({
                "name": child.name, "type": self._entry_type(child),
                "size": st.st_size, "mtime": st.st_mtime,
            })
        return {"path": str(target), "entries": entries,
                "truncated": truncated}

    def _stat(self, target: Path) -> dict:
        try:
            st = target.stat()
        except FileNotFoundError:
            raise PresenceError("arquivo nao encontrado")
        except OSError as e:
            raise PresenceError(f"nao consegui stat: {e.strerror or e}")
        return {"path": str(target), "name": target.name,
                "type": self._entry_type(target), "size": st.st_size,
                "mtime": st.st_mtime}


# ---------- dispatcher + supervisor ----------

def _parse_params(params_json) -> dict:
    """params_json do invoke: string JSON (padrao) ou dict ja parseado.

    Invalido vira {} e o executor responde erro de path — melhor que
    derrubar o dispatcher por um invoke malformado.
    """
    if isinstance(params_json, dict):
        return params_json
    if isinstance(params_json, str) and params_json.strip():
        try:
            value = json.loads(params_json)
        except json.JSONDecodeError:
            return {}
        return value if isinstance(value, dict) else {}
    return {}


async def _run_invoke(client, executor: PresenceExecutor, payload: dict,
                      cache: dict) -> None:
    """Executa 1 invoke e responde invoke-result (mesmo shape do resto
    do gateway: payload dict vira payload_json no client.invoke_result;
    erro nosso vai como {ok: false, error} DENTRO do payload, para o
    modelo ler o motivo — ok=false do protocolo e so p/ falha de
    transporte, como no continue_turn)."""
    invoke_id = str(payload.get("invoke_id") or "")
    command = str(payload.get("command_id") or "")
    params = _parse_params(payload.get("params_json"))
    result = await asyncio.to_thread(executor.execute, command, params)
    if invoke_id:
        cache[invoke_id] = result
        while len(cache) > 1000:  # mesmo teto do _routed_invokes
            cache.pop(next(iter(cache)))
        try:
            await client.invoke_result(invoke_id, result)
        except Exception as e:
            print(f"[presence] invoke_result {invoke_id[:8]} falhou: "
                  f"{e!r}", flush=True)


async def dispatch_invokes(client, executor: PresenceExecutor) -> None:
    """Consome client.invoke fora de turno ate a conexao cair.

    Cada invoke roda em task propria: o gerador continua drenando o
    waiter (frames de delta da subscription global nao acumulam na
    fila) e invokes paralelos nao se bloqueiam. Dedup por invoke_id:
    repetido (em voo ou ja respondido) recebe o resultado em cache,
    sem re-executar — re-executar gastaria rate-limit e releria disco
    por um reenvio do backend.
    """
    cache: dict[str, dict] = {}
    inflight: dict[str, asyncio.Task] = {}
    tasks: set[asyncio.Task] = set()

    def _spawn(coro) -> asyncio.Task:
        task = asyncio.create_task(coro)
        tasks.add(task)
        task.add_done_callback(tasks.discard)
        return task

    async def _duplicate(invoke_id: str) -> None:
        pending = inflight.get(invoke_id)
        if pending is not None:
            await asyncio.wait({pending})
        result = cache.get(invoke_id)
        if result is not None:
            try:
                await client.invoke_result(invoke_id, result)
            except Exception as e:
                print(f"[presence] invoke_result (dedup) "
                      f"{invoke_id[:8]} falhou: {e!r}", flush=True)

    try:
        async for payload in client.client_invokes():
            invoke_id = str(payload.get("invoke_id") or "")
            if invoke_id and (invoke_id in cache
                              or invoke_id in inflight):
                _spawn(_duplicate(invoke_id))
                continue
            task = _spawn(_run_invoke(client, executor, payload, cache))
            if invoke_id:
                inflight[invoke_id] = task
                task.add_done_callback(
                    lambda _t, i=invoke_id: inflight.pop(i, None))
    except asyncio.CancelledError:
        # shutdown/desconexao: invoke-result nao tem mais para onde ir
        for task in list(tasks):
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        raise
    if tasks:  # fim normal do gerador: espera os invokes em voo
        await asyncio.gather(*list(tasks), return_exceptions=True)


async def presence_loop(client, *, node_id: str,
                        executor: PresenceExecutor | None = None,
                        tick_s: float = 5.0, sleep=asyncio.sleep,
                        jitter=random.uniform) -> None:
    """Supervisor: mantem a conexao dedicada registrada, para sempre.

    O heartbeat derruba o WS apos 2 falhas e hoje nada reconecta idle
    (o _after_reconnect so dispara por request novo) — este loop vigia
    o ws a cada tick e refaz connect -> subscribe global -> register
    (register_device_commands ja faz os tres) com backoff exponencial
    5s->60s + jitter. Presenca nunca morre silenciosamente: cada
    reconexao loga. Cancelamento (shutdown) fecha o client.
    """
    executor = executor or PresenceExecutor()
    commands = build_commands(executor.roots)
    backoff = 5.0
    reconnects = 0
    try:
        while True:
            started = time.monotonic()
            try:
                await client.connect()
                await client.register_device_commands(
                    commands, node_id=node_id, display_name=DISPLAY_NAME)
                if reconnects:
                    print(f"[presence] reconectado ({reconnects}) "
                          f"node={node_id[:8]} raizes="
                          f"{[str(r) for r in executor.roots]}", flush=True)
                else:
                    print(f"[presence] online node={node_id[:8]} "
                          f"raizes={[str(r) for r in executor.roots]}",
                          flush=True)
                dispatcher = asyncio.create_task(
                    dispatch_invokes(client, executor))
                try:
                    while not dispatcher.done():
                        await sleep(tick_s)
                        if getattr(client, "ws", None) is None:
                            break  # heartbeat/reader derrubou: reconecta
                    if dispatcher.done() and not dispatcher.cancelled():
                        exc = dispatcher.exception()
                        if exc is not None:
                            raise exc
                finally:
                    dispatcher.cancel()
                    await asyncio.gather(dispatcher,
                                         return_exceptions=True)
            except asyncio.CancelledError:
                raise
            except Exception as e:
                print(f"[presence] conexao caiu: {e!r}", flush=True)
            # Conexao que durou >= 60s era saudavel: backoff recomeca.
            # Queda imediata em loop sobe o backoff ate o teto de 60s.
            if time.monotonic() - started >= 60.0:
                backoff = 5.0
            reconnects += 1
            delay = backoff + jitter(0, backoff * 0.2)
            print(f"[presence] reconectando em {delay:.1f}s", flush=True)
            await sleep(delay)
            backoff = min(backoff * 2, 60.0)
    except asyncio.CancelledError:
        print("[presence] encerrando (shutdown)", flush=True)
        raise
    finally:
        try:
            await client.close()
        except Exception:
            pass
