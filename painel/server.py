"""Ofertas: painel web do monitor do Telegram.

Lê os ficheiros que o monitor grava na pasta de cima (alertas.jsonl, monitor_status.json,
monitor.log e as listas de palavras-chave) e mostra-os numa página no mesmo estilo do
painel da casa. Edita as palavras-chave nos mesmos .txt que o monitor vigia (ele aplica
em até 15 s) e consegue reiniciar o monitor pela tarefa agendada.

Só biblioteca padrão: corre com o .venv do próprio monitor, sem dependências novas.
Sem senha, como o Casa em Dia: pensado para a rede de casa, nunca expor à internet.
"""
import ast
import ctypes
import json
import logging
import mimetypes
import os
import re
import subprocess
import sys
import threading
import time
from datetime import datetime, timedelta, timezone
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from logging.handlers import RotatingFileHandler
from pathlib import Path
from urllib.parse import parse_qs, urlparse

HERE = Path(__file__).resolve().parent
STATIC = HERE / "static"
MONITOR = Path(os.environ.get("OFERTAS_MONITOR_DIR", HERE.parent)).resolve()
PORT = int(os.environ.get("OFERTAS_PORT", "8450"))

EVENTS_FILE = MONITOR / "alertas.jsonl"
# Alertas de antes do alertas.jsonl, tirados uma vez do monitor.log: o log roda a 1 MB e
# apagaria o histórico antigo.
ARCHIVE_FILE = MONITOR / "alertas_antigos.jsonl"
STATUS_FILE = MONITOR / "monitor_status.json"
PHOTOS_DIR = MONITOR / "alert_photos"
LOG_FILE = MONITOR / "monitor.log"
KW_FILES = {"inclusive": MONITOR / "keywords_inclusivas.txt", "exclusive": MONITOR / "keywords_excludentes.txt"}
ARCHIVED_FILE = MONITOR / "alertas_arquivados.json"  # alertas que o usuário arquivou no painel
TASK_NAME = "Telegram Ofertas Monitor"
STALE_AFTER = 200  # s sem regravar o estado = monitor parado ou preso (o watchdog regrava a cada 60 s)

for _stream in (sys.stdout, sys.stderr):
    if _stream is not None:
        try:
            _stream.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass

_handlers = [RotatingFileHandler(HERE / "painel.log", maxBytes=500_000, backupCount=1, encoding="utf-8")]
if sys.stdout is not None:
    _handlers.append(logging.StreamHandler(sys.stdout))
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s", handlers=_handlers)
log = logging.getLogger("ofertas")


# ---------- processo do monitor ----------

def pid_alive(pid: int) -> bool:
    """os.kill(pid, 0) no Windows MATA o processo; por isso pergunta-se ao kernel."""
    if not pid or os.name != "nt":
        return False
    k32 = ctypes.windll.kernel32
    handle = k32.OpenProcess(0x1000, False, int(pid))  # PROCESS_QUERY_LIMITED_INFORMATION
    if not handle:
        return False
    try:
        code = ctypes.c_ulong()
        return bool(k32.GetExitCodeProcess(handle, ctypes.byref(code))) and code.value == 259  # STILL_ACTIVE
    finally:
        k32.CloseHandle(handle)


def monitor_status() -> dict:
    try:
        st = json.loads(STATUS_FILE.read_text(encoding="utf-8"))
    except Exception:
        return {"state": "unknown", "detail": "O monitor ainda não gravou o estado (precisa de ser reiniciado com a versão nova)."}
    age = None
    try:
        age = (datetime.now(timezone.utc) - datetime.fromisoformat(st["updated"])).total_seconds()
    except Exception:
        pass
    alive = pid_alive(st.get("pid"))
    if not alive or st.get("stopped"):
        state = "stopped"
    elif age is not None and age > STALE_AFTER:
        state = "stuck"
    elif st.get("connected"):
        state = "online"
    else:
        state = "connecting"
    return {**st, "state": state, "age": age, "alive": alive}


def monitor_pids() -> list[int]:
    out = subprocess.run(
        ["powershell", "-NoProfile", "-Command",
         "Get-CimInstance Win32_Process -Filter \"Name='pythonw.exe' or Name='python.exe'\" | "
         "Where-Object { $_.CommandLine -like '*telegram_monitor.pyw*' } | ForEach-Object { $_.ProcessId }"],
        capture_output=True, text=True, timeout=30, creationflags=0x08000000,
    ).stdout
    return [int(x) for x in out.split() if x.isdigit()]


def restart_monitor() -> dict:
    pids = monitor_pids()
    for pid in pids:
        subprocess.run(["taskkill", "/PID", str(pid), "/F"], capture_output=True, creationflags=0x08000000)
    time.sleep(2)
    r = subprocess.run(["schtasks", "/Run", "/TN", TASK_NAME], capture_output=True, text=True, creationflags=0x08000000)
    log.info("Reinício pedido: parados %s; tarefa -> %s", pids, r.returncode)
    if r.returncode != 0:
        raise RuntimeError(r.stderr.strip() or r.stdout.strip() or "a tarefa agendada não arrancou")
    return {"stopped": pids}


# ---------- eventos (alertas e ignorados) ----------

LOG_LINE = re.compile(r"^(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}) (?:🔥 \[MATCH\]|🚫 \[IGNORADO\]) Termo(?:\(s\))? (.+?) encontrado(?:\(s\))? em '(.*)'(.*)$")
POSTED = re.compile(r"postado em (\d{2}/\d{2}/\d{4} \d{2}:\d{2})")
EXCLUDED = re.compile(r"excluído por (\[.*\])")


def _split_terms(raw: str) -> dict:
    raw = raw.strip()
    if raw.startswith("["):
        try:
            return {t: t for t in ast.literal_eval(raw)}
        except Exception:
            return {raw: raw}
    terms = {}
    for part in re.findall(r'[^,(]+(?:\("[^"]*"\))?', raw):
        m = re.match(r'\s*(.+?)\s*(?:\("([^"]*)"\))?\s*$', part)
        if m and m.group(1):
            terms[m.group(1)] = m.group(2) or m.group(1)
    return terms


def legacy_events(before: datetime | None) -> list[dict]:
    """Alertas antigos, só do log (sem texto, link nem foto), de antes do alertas.jsonl existir."""
    out = []
    files = [p for p in (MONITOR / "monitor.log.2", MONITOR / "monitor.log.1", LOG_FILE) if p.exists()]
    for path in files:
        with path.open(encoding="utf-8", errors="replace") as f:
            for line in f:
                m = LOG_LINE.match(line.rstrip("\n"))
                if not m:
                    continue
                ts = datetime.strptime(m.group(1), "%Y-%m-%d %H:%M:%S").astimezone()
                if before and ts >= before:
                    continue
                tail = m.group(4)
                ignored = "[IGNORADO]" in line
                posted = POSTED.search(tail)
                exc = EXCLUDED.search(tail)
                out.append({
                    "kind": "ignored" if ignored else "sent",
                    "ts": ts.astimezone(timezone.utc).isoformat(timespec="seconds"),
                    "posted": (datetime.strptime(posted.group(1), "%d/%m/%Y %H:%M").astimezone()
                               .astimezone(timezone.utc).isoformat(timespec="seconds")) if posted else None,
                    "channel": m.group(3),
                    "terms": _split_terms(m.group(2)),
                    "excluded": ast.literal_eval(exc.group(1)) if exc else [],
                    "legacy": True,
                })
    return out


def _read_jsonl(path: Path) -> list[dict]:
    out = []
    if path.exists():
        with path.open(encoding="utf-8", errors="replace") as f:
            for line in f:
                try:
                    out.append(json.loads(line))
                except Exception:
                    continue
    return out


def ensure_archive() -> None:
    """Na primeira vez, copia para alertas_antigos.jsonl o que só existe no log."""
    if ARCHIVE_FILE.exists():
        return
    current = _read_jsonl(EVENTS_FILE)
    first = min((datetime.fromisoformat(e["ts"]) for e in current), default=datetime.now(timezone.utc))
    old = sorted(legacy_events(first), key=lambda e: e["ts"])
    tmp = ARCHIVE_FILE.with_suffix(".tmp")
    tmp.write_text("".join(json.dumps(e, ensure_ascii=False) + "\n" for e in old), encoding="utf-8")
    os.replace(tmp, ARCHIVE_FILE)
    log.info("Histórico antigo guardado: %d registos do log em %s", len(old), ARCHIVE_FILE.name)


_cache = {"key": None, "events": []}
_cache_lock = threading.Lock()


def _all_events() -> list[dict]:
    """Os dois ficheiros só são relidos quando mudam (o painel pede a cada 20 s)."""
    key = tuple((p.stat().st_mtime_ns, p.stat().st_size) if p.exists() else None for p in (ARCHIVE_FILE, EVENTS_FILE))
    with _cache_lock:
        if key == _cache["key"]:
            return _cache["events"]
        events, seen = [], set()
        for e in _read_jsonl(ARCHIVE_FILE) + _read_jsonl(EVENTS_FILE):
            if not e.get("legacy"):
                k = (e.get("kind"), e.get("chat_id"), e.get("message_id"))
                if k in seen:
                    continue  # 'Limpar histórico' pode voltar a registar o mesmo ignorado
                seen.add(k)
            events.append(e)
        events.sort(key=lambda e: e["ts"], reverse=True)
        _cache.update(key=key, events=events)
        return events


def event_key(e: dict) -> str | None:
    if e.get("legacy") or e.get("chat_id") is None:
        return None
    return f"{e['kind']}:{e['chat_id']}:{e['message_id']}"


_archived_lock = threading.Lock()


def load_archived() -> dict:
    try:
        return json.loads(ARCHIVED_FILE.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    except Exception:
        log.exception("arquivados.json ilegível; a começar vazio")
        return {}


def set_archived(keys: list[str], archived: bool) -> dict:
    with _archived_lock:
        data = load_archived()
        now = datetime.now(timezone.utc).isoformat(timespec="seconds")
        for k in keys:
            if archived:
                data[k] = now
            else:
                data.pop(k, None)
        tmp = ARCHIVED_FILE.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
        os.replace(tmp, ARCHIVED_FILE)
        return data


def load_events(days: int | None) -> list[dict]:
    events = _all_events()
    archived = load_archived()
    if days:
        cutoff = (datetime.now(timezone.utc) - timedelta(days=days)).isoformat(timespec="seconds")
        events = [e for e in events if e["ts"] >= cutoff]
    out = []
    for e in events:
        key = event_key(e)
        if e.get("photo") and not (PHOTOS_DIR / e["photo"]).exists():
            e = {**e, "photo": None}
        if key:
            e = {**e, "key": key, "archived": key in archived}
        out.append(e)
    return out


# ---------- palavras-chave (mesma regra do monitor) ----------

def keyword_regex(kw: str):
    if len(kw) >= 2 and kw.startswith('"') and kw.endswith('"'):
        exact = kw[1:-1].strip()
        return (r"(?<!\w)" + re.escape(exact) + r"(?!\w)") if exact else None
    return r"(?<!\w)" + re.escape(kw) + r"\w*"


def find_keywords(keywords, text_lower) -> dict:
    found = {}
    for kw in keywords:
        pattern = keyword_regex(kw)
        m = re.search(pattern, text_lower) if pattern else None
        if m:
            found[kw] = m.group()
    return found


def read_keywords(path: Path) -> tuple[list[str], list[str]]:
    """Devolve (cabeçalho de comentários, palavras)."""
    if not path.exists():
        return [], []
    header, words = [], []
    for line in path.read_text(encoding="utf-8").splitlines():
        s = line.strip()
        if s.startswith("#"):
            if not words:
                header.append(line.rstrip())
        elif s:
            words.append(s)
    return header, words


def clean_words(raw) -> list[str]:
    if not isinstance(raw, list):
        raise ValueError("lista inválida")
    out, seen = [], set()
    for w in raw:
        w = re.sub(r"\s+", " ", str(w)).strip().lower()
        if not w or w.startswith("#") or len(w) > 80 or w in ('""',):
            continue
        if w not in seen:
            seen.add(w)
            out.append(w)
    if len(out) > 500:
        raise ValueError("demasiadas palavras")
    return out


def write_keywords(path: Path, words: list[str]) -> None:
    header, _ = read_keywords(path)
    text = ("\n".join(header) + "\n\n" if header else "") + "\n".join(words) + "\n"
    tmp = path.with_suffix(".tmp")
    tmp.write_text(text, encoding="utf-8")
    os.replace(tmp, path)


def keywords_payload() -> dict:
    inc = read_keywords(KW_FILES["inclusive"])[1]
    exc = read_keywords(KW_FILES["exclusive"])[1]
    hits_inc, hits_exc = {}, {}
    for e in load_events(30):
        if e["kind"] == "sent":
            for t in e.get("terms", {}):
                hits_inc[t] = hits_inc.get(t, 0) + 1
        else:
            for t in e.get("excluded", []):
                hits_exc[t] = hits_exc.get(t, 0) + 1
    mtime = max((p.stat().st_mtime for p in KW_FILES.values() if p.exists()), default=0)
    return {"inclusive": inc, "exclusive": exc, "hits": {"inclusive": hits_inc, "exclusive": hits_exc}, "saved_at": mtime}


def tail_log(n: int) -> list[str]:
    if not LOG_FILE.exists():
        return []
    with LOG_FILE.open("rb") as f:
        f.seek(0, 2)
        size = f.tell()
        f.seek(max(0, size - 200_000))
        lines = f.read().decode("utf-8", errors="replace").splitlines()
    return lines[-n:]


# ---------- HTTP ----------

def asset_version() -> str:
    return format(max(int(p.stat().st_mtime) for p in STATIC.iterdir() if p.is_file()), "x")


class Handler(BaseHTTPRequestHandler):
    server_version = "Ofertas"

    def log_message(self, fmt, *args):  # sem uma linha por pedido
        pass

    def send_json(self, data, status=200):
        body = json.dumps(data, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def send_error_json(self, status, msg):
        self.send_json({"error": msg}, status)

    def send_file(self, path: Path, cache="no-cache"):
        data = path.read_bytes()
        ctype = mimetypes.guess_type(path.name)[0] or "application/octet-stream"
        if path.suffix == ".js":
            ctype = "text/javascript"
        if ctype.startswith("text/"):
            ctype += "; charset=utf-8"
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Cache-Control", cache)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def body_json(self):
        # Proteção CSRF como no Casa em Dia: só aceita JSON (um formulário de outro site não consegue mandar).
        if not self.headers.get("Content-Type", "").startswith("application/json"):
            raise PermissionError("é preciso Content-Type: application/json")
        origin = self.headers.get("Origin")
        if origin and urlparse(origin).netloc != self.headers.get("Host"):
            raise PermissionError("origem recusada")
        n = int(self.headers.get("Content-Length") or 0)
        if n > 200_000:
            raise ValueError("pedido grande demais")
        return json.loads(self.rfile.read(n) or b"{}")

    def do_GET(self):
        url = urlparse(self.path)
        q = parse_qs(url.query)
        try:
            if url.path == "/":
                v = asset_version()
                html = (STATIC / "index.html").read_text(encoding="utf-8")
                html = html.replace("/static/app.js", f"/static/app.js?v={v}").replace("/static/styles.css", f"/static/styles.css?v={v}")
                body = html.encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Cache-Control", "no-store")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
            elif url.path == "/static/app.js":
                js = (STATIC / "app.js").read_text(encoding="utf-8").replace("from './icons.js'", f"from './icons.js?v={asset_version()}'", 1)
                body = js.encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "text/javascript; charset=utf-8")
                self.send_header("Cache-Control", "no-cache")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
            elif url.path.startswith("/static/"):
                path = (STATIC / url.path[len("/static/"):]).resolve()
                if STATIC not in path.parents or not path.is_file():
                    return self.send_error_json(404, "não encontrado")
                self.send_file(path)
            elif url.path.startswith("/photos/"):
                name = url.path[len("/photos/"):]
                if not re.fullmatch(r"-?\d+_\d+\.jpg", name) or not (PHOTOS_DIR / name).is_file():
                    return self.send_error_json(404, "foto não encontrada")
                self.send_file(PHOTOS_DIR / name, cache="max-age=86400")
            elif url.path == "/api/status":
                self.send_json({"monitor": monitor_status(), "now": datetime.now(timezone.utc).isoformat(timespec="seconds")})
            elif url.path == "/api/events":
                days = q.get("days", ["30"])[0]
                self.send_json({"events": load_events(None if days == "all" else max(1, min(3650, int(days))))})
            elif url.path == "/api/keywords":
                self.send_json(keywords_payload())
            elif url.path == "/api/log":
                self.send_json({"lines": tail_log(max(10, min(1000, int(q.get("n", ["300"])[0]))))})
            else:
                self.send_error_json(404, "não encontrado")
        except Exception as exc:
            log.exception("GET %s", self.path)
            self.send_error_json(500, str(exc))

    def do_PUT(self):
        try:
            if urlparse(self.path).path != "/api/keywords":
                return self.send_error_json(404, "não encontrado")
            body = self.body_json()
            for kind, path in KW_FILES.items():
                if kind in body:
                    write_keywords(path, clean_words(body[kind]))
            log.info("Palavras-chave gravadas pelo painel")
            self.send_json(keywords_payload())
        except PermissionError as exc:
            self.send_error_json(403, str(exc))
        except (ValueError, json.JSONDecodeError) as exc:
            self.send_error_json(400, str(exc))
        except Exception as exc:
            log.exception("PUT %s", self.path)
            self.send_error_json(500, str(exc))

    def do_POST(self):
        path = urlparse(self.path).path
        try:
            body = self.body_json()
            if path == "/api/test":
                text = str(body.get("text", ""))[:5000].lower()
                inc = body.get("inclusive") or read_keywords(KW_FILES["inclusive"])[1]
                exc = body.get("exclusive") or read_keywords(KW_FILES["exclusive"])[1]
                matched = find_keywords([str(k).lower() for k in inc], text)
                excluded = find_keywords([str(k).lower() for k in exc], text)
                verdict = "ignored" if matched and excluded else "sent" if matched else "none"
                self.send_json({"matched": matched, "excluded": excluded, "verdict": verdict})
            elif path == "/api/archive":
                keys = body.get("keys")
                valid = isinstance(keys, list) and 0 < len(keys) <= 2000 and all(
                    isinstance(k, str) and re.fullmatch(r"(sent|ignored):-?\d+:\d+", k) for k in keys)
                if not valid:
                    raise ValueError("chaves inválidas")
                set_archived(keys, bool(body.get("archived", True)))
                self.send_json({"ok": True})
            elif path == "/api/restart":
                self.send_json(restart_monitor())
            else:
                self.send_error_json(404, "não encontrado")
        except PermissionError as exc:
            self.send_error_json(403, str(exc))
        except (ValueError, json.JSONDecodeError) as exc:
            self.send_error_json(400, str(exc))
        except Exception as exc:
            log.exception("POST %s", path)
            self.send_error_json(500, str(exc))


def already_running() -> bool:
    """A tarefa agendada tenta arrancar de 15 em 15 min: se a porta já responde, sai em silêncio.
    (No Windows dois servidores conseguem ligar-se à mesma porta, por isso a trava é esta.)"""
    import socket
    with socket.socket() as s:
        s.settimeout(1)
        return s.connect_ex(("127.0.0.1", PORT)) == 0


if __name__ == "__main__":
    if already_running():
        sys.exit(0)
    mimetypes.add_type("application/manifest+json", ".webmanifest")
    try:
        ensure_archive()
    except Exception:
        log.exception("Não consegui guardar o histórico antigo do log")
    log.info("Ofertas a servir em http://0.0.0.0:%d (monitor em %s)", PORT, MONITOR)
    ThreadingHTTPServer.daemon_threads = True
    ThreadingHTTPServer(("0.0.0.0", PORT), Handler).serve_forever()
