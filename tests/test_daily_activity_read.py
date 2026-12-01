import ast
from pathlib import Path
import re
from types import SimpleNamespace
import unittest


source = Path(__file__).parents[1] / 'src/task/DailyTask.py'
tree = ast.parse(source.read_text(encoding='utf-8'))
task_class = next(node for node in tree.body if isinstance(node, ast.ClassDef) and node.name == 'DailyTask')
wanted = ('get_total_daily_points', '_read_daily_points')
methods = [node for node in task_class.body
           if isinstance(node, ast.FunctionDef) and node.name in wanted]
scope = {'re': re}
exec(compile(ast.Module(body=methods, type_ignores=[]), str(source), 'exec'), scope)


class ActivityReadTests(unittest.TestCase):
    """活跃度读数：上游严格读（0..100） + 本地巡检模式的 fail-closed 语义。

    2026-11-28 上游 3.8.18 加入 `_read_daily_points`（识别失败或 >100 返回 None），
    本地 `get_total_daily_points` 改成在它外面套 3 次重试、并把 `_daily_points_read_valid`
    置成 False 后抛 ValueError——绝不把「读失败」当成 0 分。
    """

    def read(self, samples):
        task = SimpleNamespace(logs=[], waits=[], calls=0)

        def ocr(*args, **kwargs):
            sample = samples[min(task.calls, len(samples) - 1)]
            task.calls += 1
            return [SimpleNamespace(name=text) for text in sample]

        task.ocr = ocr
        task.sleep = task.waits.append
        task.info_set = lambda *entry: task.logs.append(entry)
        task.log_info = lambda *entry, **kwargs: task.logs.append(entry)
        task._read_daily_points = lambda: scope['_read_daily_points'](task)
        return task, lambda: scope['get_total_daily_points'](task)

    def test_valid_values(self):
        for value in (0, 20, 90, 100):
            task, read = self.read([[str(value)]])
            self.assertEqual(read(), value)
            self.assertTrue(task._daily_points_read_valid)
            self.assertEqual(task.calls, 1)
            self.assertIn(('total daily points', value), task.logs)

    def test_out_of_range_values_are_unreadable(self):
        # 活跃度上限就是 100；读到 110/120/240 是读错（11-27 110 分被判「奖励可领」就是这么漏的）。
        # 2026-11-29 起不再 raise（raise 会把整轮 DailyTask 打死），改成返回 None + 记 unreadable。
        for value in (101, 110, 120, 240):
            task, read = self.read([[str(value)]])
            self.assertIsNone(read())
            self.assertFalse(task._daily_points_read_valid)
            self.assertEqual(task.calls, 3)
            self.assertIn(('total daily points', 'unreadable'), task.logs)

    def test_transient_failure_recovers(self):
        task, read = self.read([[], ['100']])
        self.assertEqual(read(), 100)
        self.assertEqual(task.waits, [0.3])
        self.assertTrue(task._daily_points_read_valid)

    def test_unreadable_invalid_and_conflicting_values_fail_closed(self):
        for sample in ([], ['unknown'], ['-1'], ['110', '20'], ['20', '80']):
            task, read = self.read([sample])
            self.assertIsNone(read())
            self.assertEqual(task.calls, 3)
            self.assertFalse(task._daily_points_read_valid)
            self.assertNotIn(('total daily points', 0), task.logs)


if __name__ == '__main__':
    unittest.main()
