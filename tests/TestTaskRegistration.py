import runpy
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from ok import OK
from src.task.DailyTask import DailyTask
from src.task.GardenTask import GardenTask
from src.task.MainQuestTask import MainQuestTask
from src.task.RedeemCodeTask import RedeemCodeTask
from src.task.WWOneTimeTask import WWOneTimeTask


class TestTaskRegistration(unittest.TestCase):
    def registry(self, active):
        with patch('src.task.redeem_codes.codes_active', return_value=active):
            return runpy.run_path(str(Path(__file__).parents[1] / 'config.py'))['config']

    def test_new_manual_tasks_do_not_take_existing_numbers(self):
        # Before expiry Garden was 14. After expiry it was 13. An old -t 14
        # must not become a request to progress the story.
        for active in (True, False):
            with self.subTest(active=active):
                cfg = self.registry(active)
                previous = ['DailyTask']
                if active:
                    previous.append('RedeemCodeTask')
                previous += [
                    'FarmEchoTask', 'NightmareNestTask', 'TacetTask', 'ForgeryTask',
                    'SimulationTask', 'CultivationTask', 'MultiAccountDailyTask',
                    'MultiAccountConfigTask', 'MergeEchoTask', 'EnhanceEchoTask',
                    'ChangeEchoTask', 'GardenTask',
                ]
                expected = previous + ([] if active else ['RedeemCodeTask']) + ['MainQuestTask', 'SquareUpTask']
                self.assertEqual(cfg['onetime_tasks'], [['src.task.' + name, name] for name in expected])
                for name in ('MainQuestTask', 'SquareUpTask'):
                    self.assertNotIn(name, [cls for _, cls in cfg['trigger_tasks']])

    def test_main_quest_requires_explicit_selection(self):
        executor = Mock(scene=None, debug=False)
        daily, garden, story = (cls(executor, None) for cls in (DailyTask, GardenTask, MainQuestTask))
        executor.onetime_tasks = [daily, garden, story]
        ok = OK.__new__(OK)
        ok.task_executor = executor
        self.assertIs(ok.get_onetime_task(1), daily)
        for cls, instance in ((DailyTask, daily), (GardenTask, garden), (MainQuestTask, story)):
            self.assertIs(ok.get_onetime_task(cls.__name__), instance)
            self.assertIs(ok.get_onetime_task(f'{cls.__module__}.{cls.__name__}'), instance)
        self.assertTrue(story.visible)
        self.assertFalse(story.enabled)
        self.assertFalse(story.enable_after_start)
        self.assertFalse(story.support_schedule_task)

    def test_expired_slot_stops_before_any_input_even_if_expiry_was_during_startup(self):
        for active_at_init in (True, False):
            with self.subTest(active_at_init=active_at_init):
                with patch('src.task.RedeemCodeTask.codes_active', return_value=active_at_init):
                    task = RedeemCodeTask(Mock(scene=None), Mock(tr=str))
                self.assertEqual(task.visible, active_at_init)
                task.log_info = Mock()
                task.ensure_main = Mock()
                task.redeem_all = Mock()
                with patch('src.task.RedeemCodeTask.codes_active', return_value=False), \
                        patch.object(WWOneTimeTask, 'run') as start:
                    self.assertIs(task.run(), False)
                start.assert_not_called()
                task.ensure_main.assert_not_called()
                task.redeem_all.assert_not_called()

    def test_active_codes_keep_the_manual_entry(self):
        with patch('src.task.RedeemCodeTask.codes_active', return_value=True), \
                patch.object(WWOneTimeTask, 'run') as start:
            task = RedeemCodeTask(Mock(scene=None), None)
            task.ensure_main = Mock()
            task.redeem_all = Mock()
            task.run()
        start.assert_called_once_with(task)
        task.redeem_all.assert_called_once_with(claim_mail=True)

    def test_daily_only_requests_garden_for_incomplete_weekly_progress(self):
        for completed in (True, False):
            with self.subTest(completed=completed):
                daily = Mock()
                garden = daily.get_task_by_class.return_value
                garden.is_weekly_garden_completed.return_value = completed
                DailyTask.check_weekly_garden(daily)
                daily.get_task_by_class.assert_called_once_with(GardenTask)
                garden.open_garden_weekly_page.assert_called_once()
                if completed:
                    daily.run_task_by_class.assert_not_called()
                else:
                    daily.run_task_by_class.assert_called_once_with(GardenTask)
