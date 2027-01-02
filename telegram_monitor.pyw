import asyncio
import io
import json
import logging
import logging.handlers
import os
import re
import sys
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from telethon import TelegramClient, events
from telethon.errors import FloodWaitError
from dotenv import load_dotenv

# Rodando sem console (.pyw / pythonw), o stdout do Windows normalmente vem em
# cp1252 e quebra em qualquer print() com emoji — força UTF-8 pra não crashar.
for _stream in (sys.stdout, sys.stderr):
    if _stream is not None:
        try:
            _stream.reconfigure(encoding='utf-8', errors='replace')
        except Exception:
            pass

# Sem console não existe stderr: um traceback não tratado ou um crash nativo matava o
# processo sem deixar rastro (2026-11-12: sumiu às 22:45 sem uma linha no log). Agora
# o stderr e o faulthandler vão para um arquivo ao lado do log.
try:
    import faulthandler
    _stderr_file = open('monitor.log.stderr', 'a', encoding='utf-8', buffering=1)
    if sys.stderr is None:
        sys.stderr = _stderr_file
    faulthandler.enable(_stderr_file)
except Exception:
    pass

def _single_instance():
    """Garante uma instância só por pasta (mutex nomeado do Windows). Assim o
    Agendador de Tarefas pode chamar o atalho de tempos em tempos para religar um
    monitor que morreu: se já há um rodando, a cópia nova sai em silêncio. Espera até
    20 s porque no auto-reinício (restart_self) o processo antigo ainda está saindo.
    O Windows solta o mutex sozinho quando o processo termina, por qualquer motivo."""
    try:
        import ctypes
        import hashlib
        folder = str(Path(__file__).resolve().parent).lower()
        name = 'Local\\telegram-ofertas-monitor-' + hashlib.md5(folder.encode()).hexdigest()[:12]
        k32 = ctypes.WinDLL('kernel32', use_last_error=True)
        k32.CreateMutexW.restype = ctypes.c_void_p
        k32.CreateMutexW.argtypes = [ctypes.c_void_p, ctypes.c_bool, ctypes.c_wchar_p]
        k32.WaitForSingleObject.argtypes = [ctypes.c_void_p, ctypes.c_uint32]
        handle = k32.CreateMutexW(None, False, name)
        if not handle:
            return None
        if k32.WaitForSingleObject(handle, 20000) in (0x0, 0x80):  # livre, ou o dono morreu
            return handle
    except Exception:
        return None  # sem a trava (fora do Windows, por exemplo) segue como antes
    sys.exit(0)


_INSTANCE_MUTEX = _single_instance()

try:
    from pystray import Icon, MenuItem
    from PIL import Image, ImageDraw
    from plyer import notification
    TRAY_AVAILABLE = True
except Exception:
    TRAY_AVAILABLE = False


# OCR nativo do Windows (Windows.Media.Ocr) pra ler o preço que os canais só
# colocam dentro da imagem. Opcional: sem ele o alerta sai sem a linha de preço.
try:
    from PIL import Image as _OcrImage, ImageOps as _OcrImageOps
    from winrt.windows.media.ocr import OcrEngine
    from winrt.windows.globalization import Language
    from winrt.windows.graphics.imaging import SoftwareBitmap, BitmapPixelFormat
    from winrt.windows.storage.streams import DataWriter
    OCR_AVAILABLE = True
except Exception:
    OCR_AVAILABLE = False

# Avaliação das ofertas por modelo (opcional). Desde 2026-12-09 filtra: veredito
# 'ignorar' não gera alerta (fica no painel como ignorado). Sem avaliação, o alerta sai.
try:
    import avaliador
except Exception:
    avaliador = None
FILTER_BY_EVALUATION = True

# Log persistente: sem console (pythonw), é a única forma de saber o que aconteceu.
LOG_FILE = Path('monitor.log')
_logger = logging.getLogger('telegram_monitor')
_logger.setLevel(logging.INFO)
_file_handler = logging.handlers.RotatingFileHandler(
    LOG_FILE, maxBytes=1_000_000, backupCount=2, encoding='utf-8'
)
_file_handler.setFormatter(logging.Formatter('%(asctime)s %(message)s', datefmt='%Y-%m-%d %H:%M:%S'))
_logger.addHandler(_file_handler)


def log(msg):
    _logger.info(msg)
    try:
        print(msg)
    except Exception:
        pass


def _set_windows_user_env_var(name, value):
    import winreg
    with winreg.OpenKey(winreg.HKEY_CURRENT_USER, 'Environment', 0, winreg.KEY_SET_VALUE) as key:
        winreg.SetValueEx(key, name, 0, winreg.REG_SZ, value)
    try:
        import ctypes
        HWND_BROADCAST = 0xFFFF
        WM_SETTINGCHANGE = 0x1A
        SMTO_ABORTIFHUNG = 0x0002
        ctypes.windll.user32.SendMessageTimeoutW(
            HWND_BROADCAST, WM_SETTINGCHANGE, 0, 'Environment', SMTO_ABORTIFHUNG, 5000, None
        )
    except Exception:
        pass


def _env_line(key, value):
    """Linha KEY=valor do .env. Valores com aspas (palavra exata, '"mesa"') vão entre aspas
    duplas e escapados, senão o python-dotenv não lê a linha se ela começar com aspas."""
    if '"' in value or "'" in value or '\\' in value:
        value = '"' + value.replace('\\', '\\\\').replace('"', '\\"') + '"'
    return f'{key}={value}'


def _prompt(msg, default=''):
    suffix = f" [{default}]" if default else ""
    value = input(f"{msg}{suffix}: ").strip()
    return value or default


def run_first_time_setup():
    print("=" * 50)
    print("👋 Primeira execução — vamos configurar o monitor.")
    print("=" * 50)
    print("Obtenha suas credenciais em https://my.telegram.org (API development tools).\n")

    api_id = _prompt("TELEGRAM_API_ID")
    while not api_id.isdigit():
        api_id = _prompt("TELEGRAM_API_ID deve ser numérico, tente de novo")

    api_hash = _prompt("TELEGRAM_API_HASH")
    while not api_hash:
        api_hash = _prompt("TELEGRAM_API_HASH é obrigatório, tente de novo")

    keywords = _prompt("Palavras-chave que disparam alerta (separadas por vírgula)")
    exclude_keywords = _prompt("Palavras-chave que cancelam o alerta mesmo se bater uma acima (opcional)")
    channels = _prompt("Canais a monitorar (opcional, vazio = todos que você segue)")

    values = {
        'TELEGRAM_API_ID': api_id,
        'TELEGRAM_API_HASH': api_hash,
        'KEYWORDS': keywords,
        'EXCLUDE_KEYWORDS': exclude_keywords,
        'CHANNELS': channels,
    }

    print("\nOnde salvar essa configuração?")
    print("  1) Variável de ambiente do Windows (recomendado, permanente, fora da pasta do projeto)")
    print("  2) Arquivo .env local")
    choice = _prompt("Escolha", "1")

    for key, value in values.items():
        os.environ[key] = value

    if choice == '2':
        Path('.env').write_text(
            "\n".join(_env_line(k, v) for k, v in values.items()) + "\n", encoding='utf-8'
        )
        print(f"✅ Configuração salva em {Path('.env').resolve()}")
    else:
        try:
            for key, value in values.items():
                _set_windows_user_env_var(key, value)
            print("✅ Configuração salva nas variáveis de ambiente do Windows (visível em novos processos a partir de agora).")
        except Exception as e:
            print(f"⚠️ Não foi possível salvar como variável de ambiente ({e}). Salvando em .env local.")
            Path('.env').write_text(
                "\n".join(_env_line(k, v) for k, v in values.items()) + "\n", encoding='utf-8'
            )

    print("=" * 50 + "\n")


# Carrega as variáveis de ambiente
load_dotenv()

if not os.getenv('TELEGRAM_API_ID') or not os.getenv('TELEGRAM_API_HASH'):
    try:
        run_first_time_setup()
    except (EOFError, OSError):
        print("❌ ERRO: primeira configuração precisa rodar num terminal (não dê duplo-clique no .pyw na primeira vez).")
        sys.exit(1)

API_ID = os.getenv('TELEGRAM_API_ID')
API_HASH = os.getenv('TELEGRAM_API_HASH')

# Processa palavras-chave
keywords_raw = os.getenv('KEYWORDS', '')
KEYWORDS = [k.strip().lower() for k in keywords_raw.split(',') if k.strip()]

# Processa palavras-chave excludentes (cancelam o alerta mesmo se uma KEYWORD bateu)
exclude_keywords_raw = os.getenv('EXCLUDE_KEYWORDS', '')
EXCLUDE_KEYWORDS = [k.strip().lower() for k in exclude_keywords_raw.split(',') if k.strip()]

# Processa canais
channels_raw = os.getenv('CHANNELS', '')
CHANNELS = [c.strip() for c in channels_raw.split(',') if c.strip()]

# Validação básica
if not API_ID or not API_HASH:
    print("❌ ERRO: Configure TELEGRAM_API_ID e TELEGRAM_API_HASH (variável de ambiente ou .env)")
    sys.exit(1)

if not KEYWORDS:
    print("⚠️ AVISO: Nenhuma palavra-chave configurada. O script irá apenas logar as mensagens sem filtrar.")

# Se canais estiverem vazios, monitora todos os canais que o usuário participa
entity_list = CHANNELS if CHANNELS else None

STATE_FILE = Path('monitor_state.json')
HISTORY_FALLBACK = timedelta(hours=48)  # sem estado salvo pra um canal, procura a partir daqui


def load_state():
    if not STATE_FILE.exists():
        return {}
    try:
        return json.loads(STATE_FILE.read_text(encoding='utf-8'))
    except Exception:
        return {}


def save_state(state):
    STATE_FILE.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding='utf-8')


# Alertas cujo envio falhou: {"chat_id:message_id": tentativas}, dentro do monitor_state.json.
# O ponteiro do canal avança com as mensagens seguintes, por isso sem esta lista a
# varredura nunca voltaria a eles.
UNSENT_KEY = 'alertas_por_enviar'
MAX_SEND_ATTEMPTS = 5


def update_last_processed(chat_id, message_id, unsent=False):
    state = load_state()
    state[str(chat_id)] = max(message_id, state.get(str(chat_id), 0))
    pending = state.pop(UNSENT_KEY, {})
    key = f"{chat_id}:{message_id}"
    attempts = pending.pop(key, 0) + 1
    if unsent and attempts < MAX_SEND_ATTEMPTS:
        pending[key] = attempts
    elif unsent:
        log(f"❌ Desisti do alerta {key} ao fim de {attempts} tentativas de envio.")
    if pending:
        state[UNSENT_KEY] = pending
    save_state(state)


# Registro separado de mensagens já alertadas — sobrevive ao "Limpar histórico"
# (que só reseta o ponteiro de varredura) pra não reenviar duplicata pras
# Mensagens Salvas de algo que já tinha sido mandado antes.
ALERTED_FILE = Path('alerted_messages.json')
ALERTED_RETENTION = timedelta(days=14)


def load_alerted():
    if not ALERTED_FILE.exists():
        return {}
    try:
        return json.loads(ALERTED_FILE.read_text(encoding='utf-8'))
    except Exception:
        return {}


def save_alerted(alerted):
    ALERTED_FILE.write_text(json.dumps(alerted, ensure_ascii=False, indent=2), encoding='utf-8')


def was_already_alerted(chat_id, message_id):
    return f"{chat_id}:{message_id}" in load_alerted()


def mark_alerted(chat_id, message_id):
    alerted = load_alerted()
    cutoff = datetime.now(timezone.utc) - ALERTED_RETENTION
    alerted = {k: v for k, v in alerted.items() if datetime.fromisoformat(v) > cutoff}
    alerted[f"{chat_id}:{message_id}"] = datetime.now(timezone.utc).isoformat()
    save_alerted(alerted)


# Registro para o painel web (painel/): um JSON por linha com cada alerta enviado e
# cada mensagem ignorada por palavra excludente, mais a foto do post reduzida. O log
# não guarda o texto nem o link, por isso o painel não teria como os mostrar.
EVENTS_FILE = Path('alertas.jsonl')
PHOTOS_DIR = Path('alert_photos')
PHOTO_RETENTION = timedelta(days=60)
STATUS_FILE = Path('monitor_status.json')
EVENT_TEXT_LIMIT = 2000


def _save_alert_photo(name, photo_bytes):
    try:
        PHOTOS_DIR.mkdir(exist_ok=True)
        img = Image.open(io.BytesIO(photo_bytes)).convert('RGB')
        img.thumbnail((720, 720))
        img.save(PHOTOS_DIR / name, 'JPEG', quality=82)
        return name
    except Exception as e:
        log(f"⚠️ Não consegui guardar a foto do alerta para o painel: {e}")
        return None


def record_event(kind, chat, message, link, matched_words, excluded=(), price=None, photo_bytes=None, evaluation=None):
    """Nunca pode atrapalhar o alerta: qualquer erro aqui só vai para o log."""
    try:
        photo = None
        if photo_bytes and TRAY_AVAILABLE:  # sem Pillow (TRAY_AVAILABLE) não há foto
            photo = _save_alert_photo(f"{chat.id}_{message.id}.jpg", photo_bytes)
        text = getattr(message, 'raw_text', None) or ''
        event = {
            'kind': kind,
            'ts': datetime.now(timezone.utc).isoformat(timespec='seconds'),
            'posted': message.date.astimezone(timezone.utc).isoformat(timespec='seconds'),
            'chat_id': chat.id,
            'message_id': message.id,
            'channel': getattr(chat, 'title', None) or getattr(chat, 'username', None) or '',
            'link': link,
            'terms': matched_words,
            'excluded': list(excluded),
            'price': price,
            'photo': photo,
            'evaluation': evaluation,
            'text': text[:EVENT_TEXT_LIMIT],
        }
        with EVENTS_FILE.open('a', encoding='utf-8') as f:
            f.write(json.dumps(event, ensure_ascii=False) + '\n')
    except Exception as e:
        log(f"⚠️ Não consegui registar o evento para o painel: {e}")


def prune_alert_photos():
    try:
        cutoff = time.time() - PHOTO_RETENTION.total_seconds()
        for f in PHOTOS_DIR.glob('*.jpg'):
            if f.stat().st_mtime < cutoff:
                f.unlink()
    except Exception:
        pass


def write_status(stopped=False):
    """Estado para o painel. É regravado a cada mudança e a cada minuto pelo watchdog,
    então um 'updated' antigo quer dizer que o processo parou ou ficou preso."""
    try:
        data = {
            'pid': os.getpid(),
            'started': PROCESS_STARTED,
            'connected': bool(CONNECTED) and not stopped,
            'since': SESSION_START,
            'alerts_session': ALERTS_SENT,
            'last_alert': LAST_ALERT_SUMMARY,
            'stopped': stopped,
            'updated': datetime.now(timezone.utc).isoformat(timespec='seconds'),
        }
        tmp = STATUS_FILE.with_suffix('.tmp')
        tmp.write_text(json.dumps(data, ensure_ascii=False), encoding='utf-8')
        os.replace(tmp, STATUS_FILE)
    except Exception:
        pass


def create_tray_image():
    image = Image.new('RGB', (64, 64), color=(0, 120, 212))
    draw = ImageDraw.Draw(image)
    draw.ellipse((10, 10, 54, 54), fill='white')
    return image


def show_notification(title, message):
    if not TRAY_AVAILABLE:
        return
    try:
        notification.notify(
            title=title,
            message=message,
            app_name='Telegram Monitor',
            timeout=5,
        )
    except Exception as e:
        print(f"❌ Falha na notificação: {e}")


tray_icon = None
loop = None
ME_ID = None
SESSION_START = None
ALERTS_SENT = 0
LAST_ALERT_SUMMARY = None
CONNECTED = False
QUIT_EVENT = None  # asyncio.Event criado em main(); "Sair" na bandeja o aciona
PROCESS_STARTED = datetime.now(timezone.utc).isoformat(timespec='seconds')

# Espera entre tentativas quando o Telegram fica inacessível (queda de rede, PC
# acordando da suspensão...). Depois da última, continua tentando nesse intervalo.
RECONNECT_DELAYS = (15, 30, 60, 120, 300)
# connect() sem prazo ficou pendurado ao voltar de suspensão (2026-11-07): o monitor
# parou de vez sem nenhum erro. Se passar disso, conta como falha e tenta de novo.
CONNECT_TIMEOUT = 60


def update_tray_status():
    write_status()
    if not tray_icon:
        return
    if not CONNECTED:
        tray_icon.title = "🟡 Sem conexão com o Telegram, tentando reconectar..."
        return
    lines = [f"🟢 Conectado desde {SESSION_START}", f"{ALERTS_SENT} alerta(s) nesta sessão"]
    if LAST_ALERT_SUMMARY:
        lines.append(f"Último: {LAST_ALERT_SUMMARY}")
    tray_icon.title = "\n".join(lines)[:127]


def register_alert_sent(chat_title, matched_keywords):
    global ALERTS_SENT, LAST_ALERT_SUMMARY
    ALERTS_SENT += 1
    time_str = datetime.now().strftime('%H:%M')
    LAST_ALERT_SUMMARY = f"{time_str} {chat_title} ({', '.join(matched_keywords)})"
    update_tray_status()


def quit_action(icon, item):
    icon.stop()
    if loop and not loop.is_closed():
        if QUIT_EVENT is not None:
            loop.call_soon_threadsafe(QUIT_EVENT.set)
        asyncio.run_coroutine_threadsafe(client.disconnect(), loop)


def open_log_action(icon, item):
    try:
        os.startfile(str(LOG_FILE.resolve()))
    except Exception as e:
        log(f"❌ Erro ao abrir o log: {e}")


# Espaça os envios pra "Mensagens Salvas" pra não disparar o flood protection do
# Telegram quando muitos alertas batem de uma vez (ex.: depois de "Limpar histórico").
MIN_SEND_INTERVAL = 3.0
_send_lock = asyncio.Lock()
_last_send_at = 0.0


async def _deliver(alert_msg, photo, photo_bytes):
    # Com foto, o alerta vira a legenda da própria imagem do post: o Telegram
    # deixou de mostrar a imagem no preview do link, e é nela que está o preço.
    if photo is not None:
        try:
            await client.send_file('me', photo, caption=alert_msg)
            return
        except FloodWaitError:
            raise
        except Exception as e:
            log(f"⚠️ Não foi possível reaproveitar a foto do post ({e}); reenviando a partir do arquivo baixado.")
        if photo_bytes:
            try:
                f = io.BytesIO(photo_bytes)
                f.name = 'oferta.jpg'
                await client.send_file('me', f, caption=alert_msg)
                return
            except FloodWaitError:
                raise
            except Exception as e:
                log(f"⚠️ Falha ao enviar a foto ({e}); enviando só o texto.")
    await client.send_message('me', alert_msg)


async def send_alert(alert_msg, photo=None, photo_bytes=None):
    global _last_send_at
    async with _send_lock:
        wait = MIN_SEND_INTERVAL - (asyncio.get_event_loop().time() - _last_send_at)
        if wait > 0:
            await asyncio.sleep(wait)
        try:
            await _deliver(alert_msg, photo, photo_bytes)
        except FloodWaitError as e:
            wait_time = e.seconds + 5
            log(f"⏳ Limite de envio do Telegram atingido — aguardando {wait_time}s antes de tentar de novo.")
            show_notification(
                title='Telegram Ofertas Monitor',
                message=f"Limite de envio do Telegram atingido, pausando {wait_time}s.",
            )
            await asyncio.sleep(wait_time)
            await _deliver(alert_msg, photo, photo_bytes)
        finally:
            _last_send_at = asyncio.get_event_loop().time()


# Legenda de foto no Telegram tem limite de 1024 caracteres (contas sem Premium).
CAPTION_LIMIT = 1024
PRICE_RE = re.compile(r'\d{1,3}(?:\.\d{3})*,\d{2}')


async def _ocr_lines(img):
    img = img.convert('RGBA')
    writer = DataWriter()
    writer.write_bytes(img.tobytes('raw', 'BGRA'))
    bitmap = SoftwareBitmap.create_copy_from_buffer(
        writer.detach_buffer(), BitmapPixelFormat.BGRA8, img.width, img.height
    )
    engine = OcrEngine.try_create_from_language(Language('pt-PT')) or OcrEngine.try_create_from_user_profile_languages()
    result = await engine.recognize_async(bitmap)
    return [(line.text, max(w.bounding_rect.height for w in line.words)) for line in result.lines]


async def extract_price(photo_bytes):
    """Lê o preço atual da arte do post (selo laranja no canto inferior direito,
    padrão do Descontos Dibbs). Devolve '37,60€' ou None."""
    if not OCR_AVAILABLE or not photo_bytes:
        return None
    try:
        img = _OcrImage.open(io.BytesIO(photo_bytes)).convert('RGB')
        w, h = img.size
        # O OCR não acha o texto grande na imagem inteira; recortado no selo ele lê certo.
        crop = _OcrImageOps.grayscale(img.crop((w // 2, int(h * 0.72), w, h)))
        for scale in (1.0, 0.5):
            img_try = crop if scale == 1.0 else crop.resize((crop.width // 2, crop.height // 2))
            candidates = []
            for text, height in await _ocr_lines(img_try):
                for m in PRICE_RE.finditer(text.replace(' ', '')):
                    candidates.append((height, m.group(0)))
            if candidates:
                # O preço atual é o maior texto; o preço antigo (riscado) é menor.
                return max(candidates)[1] + '€'
    except Exception as e:
        log(f"⚠️ OCR do preço falhou: {e}")
    return None


KEYWORDS_INCLUSIVE_FILE = Path('keywords_inclusivas.txt')
KEYWORDS_EXCLUDE_FILE = Path('keywords_excludentes.txt')
KEYWORD_FILE_CHECK_INTERVAL = 15  # segundos entre checagens de mudança nos arquivos
KEYWORD_SYNTAX_HELP = (
    '# A palavra vale no começo de uma palavra do texto: rato acha "ratos", mas não\n'
    '# "barato". Entre aspas, só a palavra exata: "mesa" não acha "mesada" nem "mesas".'
)


def _read_keyword_file(path):
    if not path.exists():
        return []
    return [
        line.strip() for line in path.read_text(encoding='utf-8').splitlines()
        if line.strip() and not line.strip().startswith('#')
    ]


def _write_keyword_file(path, header, words):
    path.write_text(header.rstrip('\n') + '\n\n' + '\n'.join(words) + '\n', encoding='utf-8')


def _ensure_keyword_files():
    if not KEYWORDS_INCLUSIVE_FILE.exists():
        _write_keyword_file(
            KEYWORDS_INCLUSIVE_FILE,
            '# Palavras-chave INCLUSIVAS — uma por linha, qualquer uma dispara o alerta.\n'
            '# Linhas começando com # são comentários e não contam como palavra-chave.\n'
            + KEYWORD_SYNTAX_HELP,
            KEYWORDS,
        )
    if not KEYWORDS_EXCLUDE_FILE.exists():
        _write_keyword_file(
            KEYWORDS_EXCLUDE_FILE,
            '# Palavras-chave EXCLUDENTES — uma por linha, cancelam o alerta mesmo se\n'
            '# uma inclusiva tiver batido. Linhas começando com # são ignoradas.\n'
            + KEYWORD_SYNTAX_HELP,
            EXCLUDE_KEYWORDS,
        )


_ensure_keyword_files()
# Os .txt são a fonte única das palavras-chave (o painel e o Bloco de Notas editam-nos).
# As variáveis KEYWORDS/EXCLUDE_KEYWORDS só servem para criar os .txt na primeira vez;
# antes de 2026-12-05 o arranque lia as variáveis e os .txt só valiam depois de editados.
KEYWORDS = [k.lower() for k in _read_keyword_file(KEYWORDS_INCLUSIVE_FILE)]
EXCLUDE_KEYWORDS = [k.lower() for k in _read_keyword_file(KEYWORDS_EXCLUDE_FILE)]


def edit_keywords_action(icon, item):
    try:
        _ensure_keyword_files()
        os.startfile(str(KEYWORDS_INCLUSIVE_FILE.resolve()))
        os.startfile(str(KEYWORDS_EXCLUDE_FILE.resolve()))
        log("📝 Arquivos de palavras-chave abertos pra edição. Salve e as mudanças são aplicadas automaticamente em até 15s.")
    except Exception as e:
        log(f"❌ Erro ao abrir arquivos de palavras-chave: {e}")


def _reload_keywords_from_files():
    global KEYWORDS, EXCLUDE_KEYWORDS
    KEYWORDS = [k.lower() for k in _read_keyword_file(KEYWORDS_INCLUSIVE_FILE)]
    EXCLUDE_KEYWORDS = [k.lower() for k in _read_keyword_file(KEYWORDS_EXCLUDE_FILE)]
    log(f"🔄 Palavras-chave recarregadas do arquivo. Inclusivas: {', '.join(KEYWORDS) or '(nenhuma)'} | Excludentes: {', '.join(EXCLUDE_KEYWORDS) or '(nenhuma)'}")
    show_notification(title='Telegram Ofertas Monitor', message='Palavras-chave recarregadas do arquivo.')


async def watch_keyword_files():
    """Detecta edições nos arquivos de palavras-chave (feitas no Bloco de Notas
    pelo menu 'Editar palavras-chave') e recarrega sem precisar reiniciar."""
    last_mtimes = {}
    for path in (KEYWORDS_INCLUSIVE_FILE, KEYWORDS_EXCLUDE_FILE):
        try:
            last_mtimes[path] = path.stat().st_mtime
        except FileNotFoundError:
            pass
    while True:
        await asyncio.sleep(KEYWORD_FILE_CHECK_INTERVAL)
        changed = False
        for path in (KEYWORDS_INCLUSIVE_FILE, KEYWORDS_EXCLUDE_FILE):
            try:
                mtime = path.stat().st_mtime
            except FileNotFoundError:
                continue
            if mtime != last_mtimes.get(path):
                changed = True
            last_mtimes[path] = mtime
        if changed:
            _reload_keywords_from_files()


def clear_history_action(icon, item):
    try:
        save_state({})
        log(f"🧹 Histórico limpo. Refazendo varredura das últimas {int(HISTORY_FALLBACK.total_seconds() // 3600)}h em todos os canais (sem reenviar o que já foi alertado antes)...")
        show_notification(title='Telegram Ofertas Monitor', message='Histórico limpo — reescaneando últimas 48h.')
        if loop and not loop.is_closed():
            asyncio.run_coroutine_threadsafe(resume_missing_messages(), loop)
    except Exception as e:
        log(f"❌ Erro ao limpar histórico: {e}")


def _keyword_regex(kw):
    """Sem aspas, a palavra-chave precisa começar no início de uma palavra do texto e pode
    continuar depois, pra pegar plurais e derivados ("rato" acha "ratos", mas não
    "barato"). Entre aspas só vale a palavra exata ('"mesa"' não acha "mesada")."""
    if len(kw) >= 2 and kw.startswith('"') and kw.endswith('"'):
        exact = kw[1:-1].strip()
        if not exact:
            return None
        return r'(?<!\w)' + re.escape(exact) + r'(?!\w)'
    return r'(?<!\w)' + re.escape(kw) + r'\w*'


def find_keywords(keywords, text_lower):
    """Devolve {palavra-chave: palavra em que ela apareceu} para as que estão em text_lower."""
    found = {}
    for kw in keywords:
        pattern = _keyword_regex(kw)
        match = re.search(pattern, text_lower) if pattern else None
        if match:
            found[kw] = match.group()
    return found


def describe_matches(matched_words):
    """'rato' quando a palavra é exatamente a palavra-chave, 'rato ("ratos")' quando não é."""
    return ', '.join(
        kw if word == kw.strip('"').strip() else f'{kw} ("{word}")'
        for kw, word in matched_words.items()
    )


async def evaluate_offer(text, price, matched):
    """Falha aberta: sem avaliação o alerta sai como sempre."""
    if avaliador is None:
        return None
    try:
        return await avaliador.evaluate(text, price, matched)
    except Exception as e:
        log(f"⚠️ Avaliação indisponível ({type(e).__name__}): {str(e)[:200]}")
        return None


_MESSAGES_IN_PROGRESS = set()


async def process_message(chat, message):
    # A mesma mensagem pode chegar ao mesmo tempo pela varredura de mensagens perdidas
    # e pelo evento de mensagem nova (ex.: logo depois de reconectar). Entre conferir
    # "já alertei?" e registrar o alerta há várias esperas (foto, preço, envio), então
    # sem isso as duas cópias passavam e o alerta saía duplicado.
    key = (chat.id, message.id)
    if key in _MESSAGES_IN_PROGRESS:
        return
    _MESSAGES_IN_PROGRESS.add(key)
    try:
        if await _process_message(chat, message) is False:
            update_last_processed(chat.id, message.id, unsent=True)
    finally:
        _MESSAGES_IN_PROGRESS.discard(key)


async def _process_message(chat, message):
    """Devolve False se havia um alerta para enviar e o envio falhou."""
    # Ignora a própria conversa de Mensagens Salvas (é lá que o bot posta os alertas)
    if ME_ID is not None and chat.id == ME_ID:
        return

    message_text = getattr(message, 'raw_text', None) or getattr(message, 'message', None)
    if not message_text:
        return

    message_text_lower = message_text.lower()

    if not KEYWORDS:
        chat_title = getattr(chat, 'title', None) or getattr(chat, 'username', None) or 'Direct'
        log(f"[{chat_title}] {message_text[:100]}...")
        update_last_processed(chat.id, message.id)
        return

    matched_words = find_keywords(KEYWORDS, message_text_lower)
    matched_keywords = list(matched_words)
    excluding_keywords = list(find_keywords(EXCLUDE_KEYWORDS, message_text_lower))
    matched_label = describe_matches(matched_words)

    chat_title = getattr(chat, 'title', 'Canal Desconhecido')
    chat_username = getattr(chat, 'username', None)
    if chat_username:
        msg_link = f"https://t.me/{chat_username}/{message.id}"
    else:
        msg_link = f"https://t.me/c/{str(chat.id).replace('-100', '')}/{message.id}"

    if matched_keywords and excluding_keywords:
        if not was_already_alerted(chat.id, message.id):
            record_event('ignored', chat, message, msg_link, matched_words, excluding_keywords)
        log(f"🚫 [IGNORADO] Termo(s) {matched_keywords} encontrado(s) em '{chat_title}', mas excluído por {excluding_keywords}.")
    elif matched_keywords and was_already_alerted(chat.id, message.id):
        log(f"🔁 [DUPLICADO] Termo {matched_keywords} em '{chat_title}' já tinha sido alertado antes — não reenviando.")
    elif matched_keywords:
        posted_at = message.date.astimezone().strftime('%d/%m/%Y %H:%M')

        photo = getattr(message, 'photo', None)
        photo_bytes = None
        price = None
        if photo is not None:
            try:
                photo_bytes = await client.download_media(message, file=bytes)
            except Exception as e:
                log(f"⚠️ Não foi possível baixar a imagem do post: {e}")
            price = await extract_price(photo_bytes)

        evaluation = await evaluate_offer(message_text, price, matched_keywords)

        if FILTER_BY_EVALUATION and evaluation and evaluation.get('veredito') == 'ignorar':
            # Marca como alertada para a varredura de perdidas não a reavaliar (e pagar) de novo.
            mark_alerted(chat.id, message.id)
            record_event('ignored', chat, message, msg_link, matched_words, price=price, photo_bytes=photo_bytes, evaluation=evaluation)
            log(f"🤖 [IGNORADO PELA IA] Termo(s) {matched_label} em '{chat_title}': {evaluation.get('motivo', '')}")
            update_last_processed(chat.id, message.id)
            return

        header = (
            f"🔔 **Alerta de Oferta Encontrada!**\n\n"
            f"📌 **Termo(s) detectado(s):** {matched_label}\n"
            + (f"💶 **Preço:** {price}\n" if price else "")
            + (avaliador.describe(evaluation) if evaluation else "")
            + f"📢 **Canal:** {chat_title}\n"
            f"🕒 **Postado em:** {posted_at}\n"
            f"🔗 **Link da Mensagem:** {msg_link}\n\n"
            f"📝 **Conteúdo:**\n"
        )
        content_limit = 600
        if photo is not None:
            content_limit = min(content_limit, CAPTION_LIMIT - len(header) - 3)
        alert_msg = header + message_text[:content_limit] + ('...' if len(message_text) > content_limit else '')

        try:
            await send_alert(alert_msg, photo=photo, photo_bytes=photo_bytes)
        except Exception as e:
            log(f"❌ Erro ao enviar mensagem de alerta (mesmo após esperar o limite), tento de novo na próxima varredura: {e}")
            return False
        mark_alerted(chat.id, message.id)  # logo a seguir ao envio: um erro daqui para baixo não pode repetir o alerta
        try:
            log(f"🔥 [MATCH] Termo(s) {matched_label} encontrado(s) em '{chat_title}' (postado em {posted_at}). Alerta enviado para suas Mensagens Salvas!")
            show_notification(
                title='Oferta encontrada no Telegram',
                message=f"{chat_title}: {message_text[:120]}{'...' if len(message_text) > 120 else ''}",
            )
            register_alert_sent(chat_title, matched_keywords)
            record_event('sent', chat, message, msg_link, matched_words, price=price, photo_bytes=photo_bytes, evaluation=evaluation)
        except Exception as e:
            log(f"⚠️ Alerta enviado, mas falhou o registo dele: {e}")

    update_last_processed(chat.id, message.id)


async def scan_chat_for_missed_messages(chat):
    state = load_state()
    last_processed_id = state.get(str(chat.id))

    unsent = [int(key.rpartition(':')[2]) for key in state.get(UNSENT_KEY, {}) if key.startswith(f"{chat.id}:")]
    if unsent:
        for message_id, message in zip(unsent, await client.get_messages(chat, ids=unsent)):
            if message is None:  # apagada no canal
                update_last_processed(chat.id, message_id)
            else:
                await process_message(chat, message)

    if last_processed_id:
        messages = client.iter_messages(chat, min_id=last_processed_id, reverse=True)
    else:
        since = datetime.now(timezone.utc) - HISTORY_FALLBACK
        messages = client.iter_messages(chat, offset_date=since, reverse=True)

    async for message in messages:
        if message.id == last_processed_id:
            continue
        await process_message(chat, message)


async def resume_missing_messages(quiet=False):
    if not quiet:
        log('⏳ Verificando mensagens perdidas desde a última execução...')
    if entity_list:
        for target in entity_list:
            try:
                chat = await client.get_entity(target)
            except Exception as e:
                log(f"⚠️ Não foi possível acessar '{target}': {e}")
                continue
            await scan_chat_for_missed_messages(chat)
    else:
        async for dialog in client.iter_dialogs():
            if ME_ID is not None and dialog.entity.id == ME_ID:
                continue
            await scan_chat_for_missed_messages(dialog.entity)
    if not quiet:
        log('✅ Verificação de mensagens antigas concluída.')


# Inicializa o cliente do Telethon (cria o arquivo monitor_session.session)
client = TelegramClient('monitor_session', int(API_ID), API_HASH)

@client.on(events.NewMessage(chats=entity_list))
async def handle_new_message(event):
    chat = event.chat if event.chat else await event.get_chat()
    await process_message(chat, event.message)

def restart_self():
    """Relança o monitor do zero e encerra este processo. Depois de uma queda, o
    TelegramClient às vezes fica num estado em que connect() dá timeout para sempre,
    mesmo com a rede de volta (2026-11-11: 144 tentativas em 14 h, sem nunca voltar).
    Um processo novo, com cliente novo, resolve. As variáveis de palavras-chave/API são
    relidas do registro (o watcher dos .txt grava lá), não herdadas deste processo."""
    import subprocess
    env = dict(os.environ)
    try:
        import winreg
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, 'Environment') as key:
            for name in ('TELEGRAM_API_ID', 'TELEGRAM_API_HASH', 'KEYWORDS', 'EXCLUDE_KEYWORDS', 'CHANNELS'):
                try:
                    env[name] = winreg.QueryValueEx(key, name)[0]
                except OSError:
                    pass
    except Exception as e:
        log(f'⚠️ Não consegui reler as variáveis do registro: {e}')
    vbs = Path(__file__).resolve().parent / 'Iniciar Monitor.vbs'
    log('🔁 Reconexão não funciona neste processo. Reiniciando o monitor...')
    subprocess.Popen(['wscript.exe', str(vbs)], env=env, cwd=str(vbs.parent),
                     creationflags=0x00000008 | 0x00000200)  # DETACHED_PROCESS | NEW_PROCESS_GROUP
    if tray_icon:
        try:
            tray_icon.stop()
        except Exception:
            pass
    os._exit(0)


async def connect_with_retry(connect, timeout=None, restart_after=None):
    """Chama connect() (client.start ou client.connect) até conseguir, esperando
    RECONNECT_DELAYS entre as tentativas. O Telethon sozinho só tenta 5 vezes, com 1 s
    entre elas, e depois desiste: uma queda de rede de ~10 s derrubava o monitor de vez.
    timeout: prazo de cada tentativa (None = sem prazo; o login interativo da 1ª
    execução precisa disso). restart_after: depois de tantas falhas seguidas,
    reinicia o processo (só no caminho de reconexão). Devolve False se o usuário mandou sair enquanto esperava."""
    global CONNECTED, SESSION_START
    attempt = 0
    while not QUIT_EVENT.is_set():
        try:
            await asyncio.wait_for(connect(), timeout=timeout)
        except OSError as e:  # ConnectionError e TimeoutError são OSError
            try:  # um connect() cancelado pode deixar o cliente meio conectado
                await asyncio.wait_for(client.disconnect(), timeout=15)
            except Exception:
                pass
            delay = RECONNECT_DELAYS[min(attempt, len(RECONNECT_DELAYS) - 1)]
            attempt += 1
            if restart_after and attempt >= restart_after:
                log(f"📡 Sem conexão com o Telegram ({str(e) or e.__class__.__name__}). {attempt} tentativas falharam.")
                restart_self()
            log(f"📡 Sem conexão com o Telegram ({str(e) or e.__class__.__name__}). Tentativa {attempt} falhou, próxima em {delay}s.")
            try:
                await asyncio.wait_for(QUIT_EVENT.wait(), timeout=delay)
            except TimeoutError:
                pass
            continue
        if QUIT_EVENT.is_set():
            return False
        CONNECTED = True
        SESSION_START = datetime.now().strftime('%H:%M')
        update_tray_status()
        return True
    return False


WATCHDOG_INTERVAL = 60      # s entre verificações
WATCHDOG_PING_TIMEOUT = 25  # s para o Telegram responder a um ping
WATCHDOG_SWEEP_EVERY = 10   # a cada N verificações, varre mensagens perdidas em silêncio


async def watchdog():
    """Detecta conexão 'zumbi': o socket parece aberto mas o Telegram não entrega mais
    nada (visto em 2026-11-05, depois de standby + salto de relógio: o monitor ficou
    ~15 h mudo sem erro nenhum). A cada minuto faz um ping de verdade (get_me); se não
    responde, ou se o PC acabou de voltar de suspensão (a pausa foi bem maior que o
    intervalo), derruba a conexão para o laço do main() reconectar e recuperar o que
    se perdeu. De tempos em tempos também varre mensagens perdidas em silêncio, pra
    pegar o caso em que o ping funciona mas o fluxo de atualizações parou."""
    cycles = 0
    last = time.monotonic()
    while not QUIT_EVENT.is_set():
        try:
            await asyncio.wait_for(QUIT_EVENT.wait(), timeout=WATCHDOG_INTERVAL)
            return
        except TimeoutError:
            pass
        now = time.monotonic()
        gap, last = now - last, now
        write_status()
        if not CONNECTED or not client.is_connected():
            continue  # o laço do main() já está cuidando
        reason = None
        if gap > WATCHDOG_INTERVAL * 3:
            reason = f'o computador ficou parado por ~{int(gap)} s (suspensão?)'
        else:
            try:
                await asyncio.wait_for(client.get_me(), timeout=WATCHDOG_PING_TIMEOUT)
            except Exception as e:
                reason = f'o Telegram não respondeu ao ping ({e.__class__.__name__})'
        if reason:
            log(f'🐕 Watchdog: {reason}. Forçando reconexão.')
            try:
                await asyncio.wait_for(client.disconnect(), timeout=15)
            except Exception as e:
                log(f'⚠️ Watchdog: erro ao derrubar a conexão: {e}')
            cycles = 0
            continue
        cycles += 1
        if cycles % WATCHDOG_SWEEP_EVERY == 0:
            try:
                await resume_missing_messages(quiet=True)
            except Exception as e:
                log(f'⚠️ Watchdog: varredura periódica falhou: {e}')


async def main():
    log("="*50)
    log("✨ MONITOR DE OFERTAS TELEGRAM INICIADO ✨")
    log("="*50)
    log(f"🔍 Palavras-chave: {', '.join(KEYWORDS)}")
    if EXCLUDE_KEYWORDS:
        log(f"🚫 Palavras-chave excludentes: {', '.join(EXCLUDE_KEYWORDS)}")
    channels_desc = ', '.join(CHANNELS) if CHANNELS else 'Todos os canais que você participa'
    log(f"📢 Canais filtrados: {channels_desc}")
    log("="*50)

    # Inicia a sessão e pede autenticação no console (apenas na primeira execução)
    global loop, tray_icon, ME_ID, CONNECTED, QUIT_EVENT
    loop = asyncio.get_running_loop()
    QUIT_EVENT = asyncio.Event()
    asyncio.create_task(watch_keyword_files())
    asyncio.create_task(watchdog())
    write_status()
    prune_alert_photos()

    if TRAY_AVAILABLE:
        tray_icon = Icon(
            'telegram_monitor',
            create_tray_image(),
            'Telegram Monitor - iniciando...',
            menu=(
                MenuItem('Editar palavras-chave', edit_keywords_action),
                MenuItem('Ver histórico', open_log_action),
                MenuItem('Limpar histórico', clear_history_action),
                MenuItem('Sair', quit_action),
            ),
        )
        tray_icon.run_detached()

    try:
        if not await connect_with_retry(
                lambda: client.start(),
                CONNECT_TIMEOUT if os.path.exists('monitor_session.session') else None):
            return
        log("✅ Conectado com sucesso ao Telegram!")
        me = await client.get_me()
        ME_ID = me.id
        await resume_missing_messages()
        show_notification(
            title='Telegram Ofertas Monitor',
            message=f"Conectado e ouvindo. {channels_desc}.",
        )
        log("Listening... Pressione Ctrl+C para encerrar.\n")

        while True:
            try:
                await client.run_until_disconnected()
                reason = 'a conexão foi encerrada'
            except OSError as e:  # o Telethon desistiu de reconectar sozinho
                reason = str(e) or e.__class__.__name__
            if QUIT_EVENT.is_set():
                break
            CONNECTED = False
            update_tray_status()
            log(f"📡 Perdi a conexão com o Telegram ({reason}). Tentando reconectar...")
            if not await connect_with_retry(client.connect, CONNECT_TIMEOUT, restart_after=3):
                break
            log("✅ Reconectado ao Telegram. Buscando o que chegou enquanto estava fora...")
            try:
                await resume_missing_messages()
            except OSError as e:
                log(f"⚠️ A conexão caiu de novo durante a busca de mensagens perdidas: {e}")
    finally:
        log("👋 Monitor encerrando (saída do laço principal).")
        arm_exit_deadline()
        write_status(stopped=True)
        if client.is_connected():
            try:
                await asyncio.wait_for(client.disconnect(), timeout=15)
            except Exception as e:  # ex.: sessão SQLite bloqueada; não pode esconder o erro original
                log(f'⚠️ Erro ao desconectar na saída: {e}')
        if tray_icon:
            tray_icon.stop()

EXIT_DEADLINE = 30  # s que o encerramento tem para terminar antes de o processo ser cortado


def arm_exit_deadline():
    """Garante que o processo morre mesmo se o encerramento pendurar. Um processo preso
    segura o mutex de instância única e a sessão do Telethon, e a tarefa agendada não
    consegue religar o monitor (2026-12-04: duas cópias presas após 'database is locked')."""
    timer = threading.Timer(EXIT_DEADLINE, os._exit, args=(1,))
    timer.daemon = True
    timer.start()


if __name__ == '__main__':
    import asyncio
    exit_code = 1
    try:
        asyncio.run(main())
        exit_code = 0
    except KeyboardInterrupt:
        log("👋 Monitor encerrado pelo usuário.")
        exit_code = 0
    except Exception as e:
        log(f"❌ Erro fatal: {e}")
        _logger.exception("Traceback completo do erro fatal")
        show_notification(title='Telegram Ofertas Monitor', message=f"Encerrado com erro: {e}")
    except BaseException as e:  # CancelledError, SystemExit: não são Exception e saíam sem log
        log(f"❌ Encerrado por {e.__class__.__name__}: {e}")
        _logger.exception("Traceback completo do encerramento")
    finally:
        if tray_icon:
            try:
                tray_icon.stop()
            except Exception:
                pass
        if exit_code:
            time.sleep(5)  # tempo para a notificação de erro aparecer
        # Sai de vez: threads que sobrem (bandeja, Telethon) não podem manter o processo vivo.
        logging.shutdown()
        os._exit(exit_code)
