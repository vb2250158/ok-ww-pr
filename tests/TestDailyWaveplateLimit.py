"""Offline checks for the optional daily budget. No game client is needed."""
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from ok.util.config import Config
from src.task.DailyTask import DailyTask
from src.task.StaminaBudget import SPEND_LIMIT, SPEND_LIMIT_ENV, configured_budget


class TestDailyWaveplateLimit(unittest.TestCase):
    def test_limit_survives_sdk_load_and_reload(self):
        task = DailyTask(Mock(scene=None), Mock(tr=str))
        with tempfile.TemporaryDirectory() as folder, patch.object(Config, 'config_folder', folder):
            path = Path(folder, 'DailyTask.json')
            for value in (None, 0, 60, 180):
                with self.subTest(limit=value):
                    path.write_text(json.dumps({SPEND_LIMIT: value, 'Which Tacet Suppression to Farm': 3}),
                                    encoding='utf-8-sig')
                    for _ in range(2):
                        task.load_config()
                        self.assertEqual(task.config[SPEND_LIMIT], value)
                        self.assertIsNone(task.default_config[SPEND_LIMIT])
                        self.assertEqual(task.config['Which Tacet Suppression to Farm'], 3)
                        self.assertEqual(json.loads(path.read_text(encoding='utf-8-sig'))[SPEND_LIMIT], value)

    def test_explicit_limit_cannot_be_raised_by_invocation(self):
        for saved, override, expected in ((0, '180', 0), (60, '180', 60), (180, '60', 60),
                                          (180, '0', 0), (None, '60', 60), (60, ' ', 60)):
            with self.subTest(saved=saved, override=override), patch.dict(os.environ, {SPEND_LIMIT_ENV: override}):
                self.assertEqual(configured_budget({SPEND_LIMIT: saved}).remaining, expected)

    def test_missing_and_null_keep_legacy_behavior(self):
        with patch.dict(os.environ, {SPEND_LIMIT_ENV: ''}):
            self.assertIsNone(configured_budget({}))
            self.assertIsNone(configured_budget({SPEND_LIMIT: None}))

    def test_invalid_limit_does_not_become_unrestricted(self):
        task = DailyTask(Mock(scene=None), Mock(tr=str))
        with tempfile.TemporaryDirectory() as folder, patch.object(Config, 'config_folder', folder):
            path = Path(folder, 'DailyTask.json')
            for value in (True, 60.0, '60'):
                with self.subTest(limit=value):
                    path.write_text(json.dumps({SPEND_LIMIT: value}), encoding='utf-8')
                    task.load_config()
                    self.assertIs(type(task.config[SPEND_LIMIT]), int)
                    self.assertEqual(task.config[SPEND_LIMIT], 0)
            path.write_text('{"broken":', encoding='utf-8')
            task.load_config()
            self.assertEqual(task.config[SPEND_LIMIT], 0)

    def test_unrelated_sdk_configuration_is_unchanged(self):
        with tempfile.TemporaryDirectory() as folder:
            Path(folder, 'Example.json').write_text('{"other": 60}', encoding='utf-8')
            unrelated = Config('Example', {'other': None}, folder=folder)
            self.assertIsNone(unrelated['other'])

    def test_duplicate_and_bad_encoding_preserve_source_and_block_waveplates(self):
        task = DailyTask(Mock(scene=None), Mock(tr=str))
        with tempfile.TemporaryDirectory() as folder, patch.object(Config, 'config_folder', folder):
            path = Path(folder, 'DailyTask.json')
            for raw in (b'{"Waveplate Spend Limit":0,"Waveplate Spend Limit":null}',
                        b'{"Waveplate Spend Limit":0,"Waveplate Spend Limit":180}',
                        b'{"waveplate spend limit":0}', b'\xff\xfe\x01\x01', b'{"x":', b'[]'):
                with self.subTest(raw=raw):
                    path.write_bytes(raw)
                    task.load_config()
                    self.assertEqual(configured_budget(task.config).maximum, 0)
                    task.config.save_file()
                    self.assertEqual(path.read_bytes(), raw)

    def test_hidden_limit_is_an_execution_ceiling_not_an_account_preference(self):
        from src.task.account.RuntimeTaskConfig import account_task_config, effective_config, isolated_task_configs

        task = DailyTask(Mock(scene=None), Mock(tr=str))
        with tempfile.TemporaryDirectory() as folder, patch.object(Config, 'config_folder', folder):
            path = Path(folder, 'DailyTask.json')
            for global_cap, card_cap, want in ((0, None, 0), (0, 180, 0), (60, 180, 60),
                                                (180, 60, 60), (None, 0, 0), (None, None, None)):
                with self.subTest(global_cap=global_cap, card_cap=card_cap):
                    path.write_text(json.dumps({SPEND_LIMIT: global_cap}), encoding='utf-8')
                    task.load_config()
                    original, raw = task.config, path.read_bytes()
                    saved = {SPEND_LIMIT: card_cap, 'Which Tacet Suppression to Farm': 3}
                    self.assertEqual(effective_config(task, saved)[SPEND_LIMIT], card_cap)
                    with isolated_task_configs([task]), account_task_config(task, saved):
                        self.assertEqual(task.config[SPEND_LIMIT], want)
                        self.assertEqual(task.config['Which Tacet Suppression to Farm'], 3)
                        if want is not None:
                            task.config[SPEND_LIMIT] = 180
                            self.assertEqual(configured_budget(task.config).maximum, want)
                    self.assertIs(task.config, original)
                    self.assertEqual(path.read_bytes(), raw)
                    self.assertEqual(saved[SPEND_LIMIT], card_cap)

    def test_duplicate_on_one_card_does_not_mutate_other_accounts(self):
        from src.task.account.MultiAccountConfigStore import MultiAccountConfigStore
        from src.task.account.RuntimeTaskConfig import account_task_config, isolated_task_configs

        task = DailyTask(Mock(scene=None), Mock(tr=str))
        with tempfile.TemporaryDirectory() as folder, patch.object(Config, 'config_folder', folder):
            task.load_config()
            store = MultiAccountConfigStore(folder)
            raw = (b'{"accounts":[{"account_key":"alpha","task":null,"config":{"Waveplate Spend Limit":0,'
                   b'"Waveplate Spend Limit":180}},{"account_key":"beta","task":null,'
                   b'"config":{"Waveplate Spend Limit":60}}]}')
            store.path.write_bytes(raw)
            cards = store.load()
            for card, expected in zip(cards, (0, 60), strict=True):
                with isolated_task_configs([task]), account_task_config(task, card['config']):
                    self.assertEqual(configured_budget(task.config).maximum, expected)
            self.assertEqual(store.path.read_bytes(), raw)

    def test_duplicate_card_container_cannot_drop_zero(self):
        from src.task.account.MultiAccountConfigStore import MultiAccountConfigStore

        daily = '"task":{"module":"src.task.DailyTask","class":"DailyTask"}'
        with tempfile.TemporaryDirectory() as folder:
            store = MultiAccountConfigStore(folder)
            first = '{"account_key":"one",' + daily + ',"config":{"Waveplate Spend Limit":0},"config":{}}'
            second = '{"account_key":"two",' + daily + ',"config":{"Waveplate Spend Limit":60}}'
            content = '{"accounts":[' + first + ',' + second + ']}'
            store.path.write_text(content, encoding='utf-8')
            self.assertEqual([entry['config'][SPEND_LIMIT] for entry in store.load()], [0, 60])
            self.assertEqual(store.path.read_text(encoding='utf-8'), content)

    def test_duplicate_identity_or_account_list_never_selects_a_last_value(self):
        from src.task.account.MultiAccountConfigStore import MultiAccountConfigStore

        with tempfile.TemporaryDirectory() as folder:
            store = MultiAccountConfigStore(folder)
            for extra in ('"task":null,', '"enabled":false,', '"account_key":"other",'):
                content = '{"accounts":[{' + extra + '"account_key":"test","enabled":true,"task":null,"config":{}}]}'
                store.path.write_text(content, encoding='utf-8')
                with self.assertRaises(ValueError):
                    store.load()
                self.assertEqual(store.path.read_text(encoding='utf-8'), content)
            store.path.write_text('{"accounts":[],"accounts":[]}', encoding='utf-8')
            with self.assertRaises(ValueError):
                store.load()
