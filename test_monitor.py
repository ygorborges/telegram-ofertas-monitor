"""Alertas que falham ao enviar. Corre uma cópia do monitor numa pasta temporária, sem rede,
sem bandeja e com um cliente a fingir: nunca toca na sessão nem nos dados reais."""
import importlib.util
import os
import shutil
import sys
import tempfile
import unittest
from datetime import datetime, timezone
from importlib.machinery import SourceFileLoader
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

SOURCE = Path(__file__).resolve().parent / 'telegram_monitor.pyw'


def load_monitor(folder):
    copy = shutil.copy(SOURCE, folder)
    os.chdir(folder)
    env = {'TELEGRAM_API_ID': '1', 'TELEGRAM_API_HASH': 'x', 'KEYWORDS': 'produto', 'EXCLUDE_KEYWORDS': '', 'CHANNELS': ''}
    with mock.patch.dict(os.environ, env), mock.patch.dict(sys.modules, {'pystray': None, 'avaliador': None}), \
            mock.patch('telethon.TelegramClient'):
        loader = SourceFileLoader('monitor_em_teste', copy)
        module = importlib.util.module_from_spec(importlib.util.spec_from_loader(loader.name, loader))
        loader.exec_module(module)
    return module


class FakeClient:
    def __init__(self, messages):
        self.messages, self.fail, self.sent = messages, 0, []

    async def send_message(self, to, text):
        if self.fail > 0:
            self.fail -= 1
            raise OSError('sem rede')
        self.sent.append(text)

    async def get_messages(self, chat, ids):
        return [self.messages.get(i) for i in ids]

    async def iter_messages(self, chat, min_id=0, offset_date=None, reverse=True):
        for i in sorted(self.messages):
            if i > min_id:
                yield self.messages[i]


class EnvioFalhado(unittest.IsolatedAsyncioTestCase):
    @classmethod
    def setUpClass(cls):
        cls.cwd = os.getcwd()
        cls.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        cls.m = load_monitor(cls.tmp.name)
        cls.m.MIN_SEND_INTERVAL = 0

    @classmethod
    def tearDownClass(cls):
        cls.m._file_handler.close()
        os.chdir(cls.cwd)
        cls.tmp.cleanup()

    def setUp(self):
        for f in (self.m.STATE_FILE, self.m.ALERTED_FILE, self.m.EVENTS_FILE):
            f.unlink(missing_ok=True)
        self.chat = SimpleNamespace(id=7, title='Canal', username='canal')
        self.messages = {i: SimpleNamespace(id=i, raw_text=f'produto {i}', date=datetime.now(timezone.utc), photo=None) for i in (1, 2)}
        self.client = self.m.client = FakeClient(self.messages)

    def sent(self, i):
        return sum(f'produto {i}' in text for text in self.client.sent)

    async def test_falha_e_sai_na_varredura_seguinte(self):
        self.client.fail = 1
        await self.m.process_message(self.chat, self.messages[1])
        await self.m.process_message(self.chat, self.messages[2])   # a seguinte passa e leva o ponteiro para a frente
        self.assertEqual((self.sent(1), self.sent(2)), (0, 1))
        for _ in range(2):      # a segunda varredura já não tem nada a reenviar
            await self.m.scan_chat_for_missed_messages(self.chat)
        self.assertEqual((self.sent(1), self.sent(2)), (1, 1))
        self.assertEqual(self.m.load_state(), {'7': 2})

    async def test_desiste_ao_fim_de_algumas_tentativas(self):
        self.client.fail = 10 ** 6
        await self.m.process_message(self.chat, self.messages[2])
        for _ in range(20):
            await self.m.scan_chat_for_missed_messages(self.chat)
        self.assertEqual(10 ** 6 - self.client.fail, self.m.MAX_SEND_ATTEMPTS)
        self.assertEqual(self.m.load_state(), {'7': 2})

    async def test_mensagem_apagada_deixa_de_ser_procurada(self):
        self.client.fail = 1
        await self.m.process_message(self.chat, self.messages.pop(2))
        await self.m.scan_chat_for_missed_messages(self.chat)
        self.assertEqual(self.m.load_state(), {'7': 2})

    async def test_erro_depois_do_envio_nao_repete_o_alerta(self):
        with mock.patch.object(self.m, 'register_alert_sent', side_effect=RuntimeError('bandeja')):
            await self.m.process_message(self.chat, self.messages[2])
        await self.m.scan_chat_for_missed_messages(self.chat)
        self.assertEqual(self.sent(2), 1)


if __name__ == '__main__':
    unittest.main()
