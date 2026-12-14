import ctypes
import re
from ctypes import wintypes

import win32con
import win32gui
import win32process

from ok import Box
from ok.task.exceptions import TaskDisabledException, WaitFailedException
from src.task.DailyTask import DailyTask, DAILY_PROGRESS_INSPECTION_ONLY, DAILY_PROGRESS_INSPECTION_ACCOUNT, DAILY_REWARD_STATUS_INSPECTION_ONLY, BATTLE_PASS_STATUS_INSPECTION_ONLY
from src.task.WWOneTimeTask import WWOneTimeTask
from src.task.BaseCombatTask import BaseCombatTask
from src.task.BaseWWTask import LOGIN_TEXTS
from src.task.MouseResetTask import MouseResetTask
from src.task.task_icons import task_icon
from src.task.StaminaBudget import CURRENT_STATE_INSPECTION

account_pattern = re.compile(r'\*\*\*\*')
SAVED_ACCOUNTS = 'Saved Accounts'
CONTINUE_PROMPT_PATTERN = re.compile(
    r'点击(?:任意)?空白处(?:继续|关闭)|點擊(?:任意)?空白處(?:繼續|關閉)|'
    r'(?:click|tap)\s+(?:anywhere|(?:the\s+)?blank\s+(?:area|space))\s+to\s+(?:continue|close)|'
    r'(?:click|tap)\s+to\s+continue',
    re.IGNORECASE,
)
PER_ACCOUNT_CONFIGURATION = 'Per-account Configuration'
ACCOUNT_CONFIGURATION = 'Account Configuration'

CB_GETCOUNT, CB_GETCURSEL, CB_GETLBTEXT, CB_GETLBTEXTLEN, CB_SETCURSEL = 0x146, 0x147, 0x148, 0x149, 0x14E
CBN_SELCHANGE = 1
_SendMessageW = ctypes.windll.user32.SendMessageW
_SendMessageW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
_SendMessageW.restype = ctypes.c_ssize_t


def normalize_account_name(account):
    # The selected native/OCR label is identity evidence, not an OCR suggestion.
    # Preserve it byte-for-byte; no case, digit or domain-spelling aliases.
    return account if isinstance(account, str) else None


def ambiguous_account_key(account):
    # Conservative rejection only. Never use this key to select or confirm identity.
    return account.lower().replace('0', 'o').replace('.con', '.com').casefold()


def configured_accounts(config):
    """Keep the user's order; missing or ambiguous scope must not run a client."""
    accounts = config.get(SAVED_ACCOUNTS)
    if not isinstance(accounts, list) or not accounts:
        raise ValueError('account_selection_required: configure an ordered Saved Accounts list')
    seen = set()
    for account in accounts:
        if (not isinstance(account, str) or not account.strip() or account != account.strip()
                or any(ord(char) < 32 for char in account)):
            raise ValueError('account_selection_invalid: saved account labels must be nonempty strings')
        key = ambiguous_account_key(account)
        if key in seen:
            raise ValueError('account_selection_ambiguous: saved account labels collide')
        seen.add(key)
    return tuple(accounts)


def next_requested_account(task):
    return next((name for name in task._requested_accounts if not task._is_done(name)), None)


def find_login_combo(game_hwnd):
    """国际服 KRSDK 登录框是原生 #32770 对话框，账号列表是标准 ComboBox。
    后台模式下点击下拉列表项后选择会被撤销（#1316 #1678），所以能找到时直接读写 ComboBox。找不到返回 None。"""
    if not game_hwnd or not win32gui.IsWindow(game_hwnd):
        return None
    _, game_pid = win32process.GetWindowThreadProcessId(game_hwnd)
    combos = []

    def on_child(child, _):
        if (win32gui.GetClassName(child) == 'ComboBox' and win32gui.IsWindowVisible(child)
                and _SendMessageW(child, CB_GETCOUNT, 0, 0) > 0):
            combos.append(child)

    def on_top(hwnd, _):
        if (win32gui.GetClassName(hwnd) == '#32770' and win32gui.IsWindowVisible(hwnd)
                and win32process.GetWindowThreadProcessId(hwnd)[1] == game_pid):
            win32gui.EnumChildWindows(hwnd, on_child, None)

    win32gui.EnumWindows(on_top, None)
    return combos[0] if combos else None


def combo_items(combo):
    items = []
    for i in range(_SendMessageW(combo, CB_GETCOUNT, 0, 0)):
        buf = ctypes.create_unicode_buffer(max(_SendMessageW(combo, CB_GETLBTEXTLEN, i, 0), 0) + 1)
        _SendMessageW(combo, CB_GETLBTEXT, i, ctypes.addressof(buf))
        items.append(buf.value)
    return items


def combo_selected_item(combo):
    index = _SendMessageW(combo, CB_GETCURSEL, 0, 0)
    items = combo_items(combo)
    return items[index] if 0 <= index < len(items) else None


def select_combo_item(combo, index):
    """选中后通知父窗口 CBN_SELCHANGE，和用户手动选择一样让登录框更新当前账号。"""
    _SendMessageW(combo, CB_SETCURSEL, index, 0)
    parent = win32gui.GetParent(combo)
    _SendMessageW(parent, win32con.WM_COMMAND, (CBN_SELCHANGE << 16) | win32gui.GetDlgCtrlID(combo), combo)
    return _SendMessageW(combo, CB_GETCURSEL, 0, 0) == index


class MultiAccountDailyTask(WWOneTimeTask, BaseCombatTask):

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.name = "👥 Multi Account Daily Task"
        self.icon = task_icon('multi-account')
        self.group_name = 'Multi-account'
        self.group_icon = task_icon('multi-account')
        self.description = "Automatically switch accounts and run Daily Task for each account"
        self.default_config[SAVED_ACCOUNTS] = []
        self.config_description.update({
            SAVED_ACCOUNTS: 'Saved-login labels in execution order. Daily mode requires a nonempty '
                            'list and never runs other accounts. This is a selection, not identity evidence.'
        })
        self.add_exit_after_config()
        self.default_config[PER_ACCOUNT_CONFIGURATION] = False
        self.config_description.update({
            PER_ACCOUNT_CONFIGURATION: 'Configure tasks separately for each account. When disabled, run the original multi-account daily task.',
            ACCOUNT_CONFIGURATION: 'Edit account order, enabled accounts, tasks and task settings.',
        })
        self.config_type.update({
            PER_ACCOUNT_CONFIGURATION: {'sub_configs': {True: [ACCOUNT_CONFIGURATION]}},
            ACCOUNT_CONFIGURATION: {
                'type': 'button', 'text': 'Configure Accounts', 'callback': self.configure_accounts,
            },
        })
        self.done_set = set()
        self.all_accounts = set()
        self.support_schedule_task = True

    def _mark_done(self, account):
        normalized = normalize_account_name(account)
        if normalized:
            self.done_set.add(normalized)

    def _is_done(self, account):
        return normalize_account_name(account) in self.done_set

    def _same_account(self, left, right):
        return isinstance(left, str) and bool(left) and isinstance(right, str) and left == right

    def run(self):
        self.done_set.clear()
        self.all_accounts.clear()

        daily_task = self.get_task_by_class(DailyTask)
        daily_config = daily_task.config if daily_task is not None else {}
        modes = [daily_config.get(mode, False) for mode in (
            DAILY_PROGRESS_INSPECTION_ONLY, DAILY_REWARD_STATUS_INSPECTION_ONLY, BATTLE_PASS_STATUS_INSPECTION_ONLY,
            CURRENT_STATE_INSPECTION)]
        if any(type(mode) is not bool for mode in modes) or sum(modes) > 1:
            raise ValueError('inspection_mode_invalid: choose exactly one boolean inspection mode')
        inspection_only = any(modes)
        # Login/entry occurs on this task before DailyTask runs. Carry the same
        # no-reward policy across that boundary; never claim to reach inspection.
        self.readonly_inspection = inspection_only
        if not inspection_only and self.config.get(PER_ACCOUNT_CONFIGURATION, False):
            from src.task.MultiAccountConfigTask import MultiAccountConfigTask
            return self.run_task_by_class(MultiAccountConfigTask)
        inspection_account = daily_config.get(DAILY_PROGRESS_INSPECTION_ACCOUNT, '') if inspection_only else ''
        self._requested_accounts = configured_accounts(
            {SAVED_ACCOUNTS: [inspection_account]} if inspection_only else self.config)
        WWOneTimeTask.run(self)
        # Inspection uses the same exact saved-account selection as daily mode.
        # Never auto-login an unknown client or enumerate other accounts first.
        self._prepare_first_account_login()

        self.info_set('Completed', self.done_set)

        while next_account := self._select_and_login_account():
            if self._requested_accounts is not None:
                expected = next_requested_account(self)
                if not expected or not self._same_account(next_account, expected):
                    raise WaitFailedException('account_selection_unconfirmed: refusing to start DailyTask')
            self.info_set('Completed', self.done_set)
            self.run_task_by_class(DailyTask)
            self._mark_done(next_account)
            if inspection_account:
                return
            self.ensure_main(time_out=100)
            self._switch_to_login()

        if inspection_account:
            raise Exception('Requested saved account was not found for daily inspection')
        if self._requested_accounts is not None and next_requested_account(self):
            raise WaitFailedException('account_not_available: requested saved account was not confirmed')

    def _prepare_first_account_login(self):
        # Do not auto-login an unknown current client just to identify it later.
        # A cold CN client can stop at the title page with no account picker.
        # Open only the recognized account control, never its Connect button.
        title_opened = False
        logout_confirmed = False
        login_opened = False

        def ready():
            nonlocal title_opened, logout_confirmed, login_opened
            if self._login_combo() or self.do_find_account_drop_down():
                return 'login'
            if self.in_team_and_world():
                return 'world'
            if title_opened and not logout_confirmed and self._title_logout_confirmation():
                self.sleep(0.5)
                self.next_frame()
                if self._login_combo() or self.do_find_account_drop_down():
                    return 'login'
                if confirmation := self._title_logout_confirmation():
                    # A failed or uncertain click must never be retried. The
                    # original login deadline still bounds the next transition.
                    logout_confirmed = True
                    self.log_info('Confirming recognized title-page logout once; saved-account selection still required')
                    self.click(confirmation, after_sleep=0.5)
                return None
            if not login_opened and self._title_logged_out_login_entry():
                self.sleep(0.5)
                self.next_frame()
                if self._login_combo() or self.do_find_account_drop_down():
                    return 'login'
                if self.in_team_and_world():
                    return 'world'
                if entry := self._title_logged_out_login_entry():
                    # Opening the picker does not confirm or select an account.
                    # Set before clicking so an uncertain result is never retried.
                    login_opened = True
                    self.log_info('Opening recognized logged-out title login once; saved-account selection still required')
                    self.click(entry, after_sleep=0.5)
                return None
            if not title_opened and self._title_account_entry():
                self.sleep(0.5)
                self.next_frame()
                if self._login_combo() or self.do_find_account_drop_down():
                    return 'login'
                if self.in_team_and_world():
                    return 'world'
                if entry := self._title_account_entry():
                    title_opened = True
                    self.log_info('Opening recognized title-page account list; no login or daily action')
                    self.click(entry, after_sleep=0.5)
            return None
        state = self.wait_until(ready, time_out=100, raise_if_not_found=False)
        if state == 'world':
            self.ensure_main(time_out=100)
            self._switch_to_login()
        elif state != 'login':
            raise WaitFailedException('account_login_screen_unavailable: saved-account list or world not recognized within 100 seconds; no daily actions started')

    def _title_account_entry(self):
        # Qualify the exact source frame with both the native icon template and
        # the visible CN title anchors. An overlaid credential/verification form
        # must not be dismissed even if its title background remains visible.
        entry = self.find_one('switch_account', vertical_variance=0.1, threshold=0.8)
        if not entry:
            return None
        texts = self.ocr()
        if self.find_boxes(texts, match=re.compile(r'^确认(?:登出|退出)(?:账号[?？])?$')):
            return None  # Never click the title control through an existing modal.
        if self.find_boxes(texts, match=re.compile(
                r'密码|密碼|验证码|驗證碼|验证|驗證|手机号|手機號|短信|电子邮箱|電子郵箱|'
                r'password|verification|captcha|one.time.code', re.IGNORECASE)):
            return None
        connect = self.find_boxes(texts, boundary=self.box_of_screen(0.30, 0.90, 0.70, 0.99),
                                  match=re.compile(r'^点击连接$'))
        account = self.find_boxes(texts, boundary=self.box_of_screen(0.90, 0.40, 1.0, 0.65),
                                  match=re.compile(r'^账号$'))
        return entry if len(connect or []) == 1 and len(account or []) == 1 else None

    def _title_logout_confirmation(self):
        # Only the observed CN account-logout modal is eligible. This predicate
        # is acted on solely after this invocation opened the title account menu.
        texts = self.ocr()
        if self.find_boxes(texts, match=re.compile(
                r'密码|密碼|验证码|驗證碼|验证|驗證|手机号|手機號|短信|电子邮箱|電子郵箱|'
                r'支付|付款|购买|購買|充值|授权|授權|password|verification|captcha|one.time.code',
                re.IGNORECASE)):
            return None
        anchors = (
            (r'^提示$', (0.20, 0.27, 0.38, 0.40)),
            (r'^确认登出账号[?？]$', (0.30, 0.40, 0.70, 0.55)),
            (r'^取消$', (0.25, 0.55, 0.45, 0.70)),
            (r'^确认登出$', (0.55, 0.55, 0.75, 0.70)),
        )
        matched = []
        for text, bounds in anchors:
            hits = self.find_boxes(texts, match=re.compile(text))
            if len(hits or []) != 1 or getattr(hits[0], 'confidence', 0) < 0.8:
                return None
            if not self.find_boxes(hits, boundary=self.box_of_screen(*bounds)):
                return None
            matched.append(hits[0])
        return matched[-1]

    def _title_logged_out_login_entry(self):
        # The observed CN logged-out page has right-side Exit/Login/Settings.
        # Qualify all three from one frame; never click through an account form
        # or modal, and never use the logged-in title's Connect action.
        texts = self.ocr()
        anchors = (
            (r'^退出$', (0.90, 0.15, 1.0, 0.23)),
            (r'^登入$', (0.90, 0.27, 1.0, 0.36)),
            (r'^设置$', (0.90, 0.39, 1.0, 0.48)),
        )
        matched = []
        for text, bounds in anchors:
            hits = self.find_boxes(texts, match=re.compile(text))
            if len(hits or []) != 1 or not 0.8 <= getattr(hits[0], 'confidence', 0) <= 1.0:
                return None
            if not self.find_boxes(hits, boundary=self.box_of_screen(*bounds)):
                return None
            matched.append(hits[0])
        # Known title labels may accompany the three controls. Any other OCR
        # text, including an unfamiliar challenge or error, blocks the click.
        # Match both text and location; do not guess from a modal keyword list.
        static_labels = (
            (r'^(?:[鸣呜]潮|WUTHERING\s*WAVES)$', (0.0, 0.0, 0.14, 0.13)),
            (r'^G$', (0.93, 0.13, 0.97, 0.18)),
            (r'^CN_Windows_Product_[0-9._]+(?:\s*\*\s*HD)?$', (0.45, 0.0, 1.0, 0.10)),
            (r'^(?:16\+|CADPA|适龄提示|登录状态[：:]\s*0)$', (0.90, 0.86, 1.0, 1.0)),
        )
        for box in texts:
            if any(box is control for control in matched):
                continue
            if not any(self.find_boxes([box], match=re.compile(text),
                                       boundary=self.box_of_screen(*bounds))
                       for text, bounds in static_labels):
                return None
        return matched[1]

    def configure_accounts(self):
        # Config button callbacks run on the Qt thread; game work stays in run().
        from PySide6.QtWidgets import QApplication
        from src.gui.MultiAccountConfigDialog import MultiAccountConfigDialog

        dialog = MultiAccountConfigDialog(QApplication.activeWindow(), self)
        try:
            dialog.exec()
        finally:
            dialog.deleteLater()

    def _click_center_offset(self, offset_x, offset_y, after_sleep=0.5):
        h, w = self.frame.shape[:2]
        rel_x = 0.5 + offset_x / w
        rel_y = 0.5 + offset_y / h
        self.click_relative(rel_x, rel_y, after_sleep=after_sleep)

    def _dismiss_continue_prompt(self):
        prompt_box = self.box_of_screen(0.22, 0.82, 0.78, 0.96, hcenter=True, vcenter=True, name='continue_prompt')
        matches = self.ocr(box=prompt_box, match=CONTINUE_PROMPT_PATTERN)
        if not matches:
            return False
        self.log_info(self.tr('Dismissing continue prompt before switching account'))
        self.click(matches[0], after_sleep=1)
        return True

    def _open_esc_menu(self):
        max_attempts = 3
        for attempt in range(max_attempts):
            if self.find_one('esc_setting'):
                return True
            self.handle_monthly_card()
            self.send_key('esc', after_sleep=1.5)
            if self.wait_feature('esc_setting', time_out=10, raise_if_not_found=False):
                return True
            if attempt == max_attempts - 1:
                break
            if self.handle_monthly_card():
                continue
            if not self.in_team_and_world():
                if self._login_combo() or self.do_find_account_drop_down():
                    return False
                if self._dismiss_continue_prompt():
                    self.wait_in_team_and_world(time_out=10, raise_if_not_found=False)
                    continue
                self.wait_in_team_and_world(time_out=10, raise_if_not_found=False, esc=True)
        raise WaitFailedException(self.tr('Failed to open ESC menu'))

    def _switch_to_login(self):
        self.log_info(self.tr('Switching back to login screen'))
        if self._open_esc_menu():
            for attempt in range(2):
                self.click_relative(0.04, 0.96, after_sleep=1)
                if self.click_confirm(timeout=10):
                    break
                if not self.find_one('esc_setting'):
                    break
                if attempt == 1:
                    raise WaitFailedException(self.tr('Failed to confirm logout'))
        self._wait_for_login_screen()
        self.log_info(self.tr('Back at login screen'))

    def _wait_for_login_screen(self):
        # 登录框显示的账号没有 **** 时（非邮箱/手机号账号）OCR 等不到下拉框，原生 ComboBox 也算回到登录界面
        self.wait_until(lambda: self._login_combo() or self.do_find_account_drop_down(),
                        time_out=60, settle_time=2, raise_if_not_found=True)

    def _login_combo(self):
        window = self.hwnd
        if getattr(window, 'is_child_session', False):
            return None
        return find_login_combo(getattr(window, 'hwnd', 0))

    def _select_account_by_combo(self, combo):
        accounts = combo_items(combo)
        for name in accounts:
            self.all_accounts.add(normalize_account_name(name))
        self.info_set('All Accounts', self.all_accounts)
        requested = getattr(self, '_requested_accounts', None)
        target = next_requested_account(self) if requested is not None else None
        if requested is not None and target is None:
            return None
        if target is not None and sum(ambiguous_account_key(name) == ambiguous_account_key(target) for name in accounts) > 1:
            raise WaitFailedException('account_selection_ambiguous: multiple saved entries match the requested account')
        for index, name in enumerate(accounts):
            if self._is_done(name):
                continue
            if target is not None and not self._same_account(name, target):
                continue
            if not select_combo_item(combo, index):
                raise WaitFailedException('account_selection_unconfirmed: saved selection did not stick')
            self.log_info(self.tr('Confirmed selected account: {account}').format(account=name))
            return name
        if target is not None:
            raise WaitFailedException('account_not_available: requested account is not in the saved login list')
        return None

    def _detect_current_account_from_login(self):
        if combo := self._login_combo():
            if account := combo_selected_item(combo):
                self.log_info(self.tr('Current account: {account}').format(account=account))
                return account
        # An arbitrary OCR match from an open list is not a selected account.
        if account := self.do_find_account_drop_down():
            self.log_info(self.tr('Current account: {account}').format(account=account))
            return account.name
        return None

    def _click_account_in_list(self):
        accounts = self.ocr(match=account_pattern)
        next_account = None
        requested = getattr(self, '_requested_accounts', None)
        target = next_requested_account(self) if requested is not None else None
        if requested is not None and target is None:
            return None
        # Identical masked text at different rows can still mean different
        # accounts. Without physical-row proof, do not deduplicate OCR boxes.
        if target is not None and sum(ambiguous_account_key(box.name) == ambiguous_account_key(target) for box in accounts) > 1:
            raise WaitFailedException('account_selection_ambiguous: multiple OCR labels match the requested account')
        # Keep upstream short click + sleep; retain physical-row target guard.
        for account in accounts:
            self.all_accounts.add(normalize_account_name(account.name))
            self.info_set('All Accounts', self.all_accounts)
            if (next_account is None and not self._is_done(account.name)
                    and (target is None or self._same_account(account.name, target))):
                next_account = account.name
                self.log_info(self.tr('Click target account: {name} at box ({x},{y}) {w}x{h}').format(
                    name=account.name,
                    x=getattr(account, 'x', 0), y=getattr(account, 'y', 0),
                    w=getattr(account, 'width', 0), h=getattr(account, 'height', 0)))
                self.click(account, down_time=0.1)
                self.sleep(1.5)
        self.log_info(self.tr('Click next account: {account}').format(account=next_account))
        return next_account

    def _select_account_by_keyboard(self):
        """键盘 fallback：用上下箭头 + 回车选择目标账号"""
        accounts = self.ocr(match=account_pattern)
        if not accounts:
            return None

        target_index = None
        target_name = None
        for idx, account in enumerate(accounts):
            name = account.name
            self.all_accounts.add(normalize_account_name(name))
            if target_index is None and not self._is_done(name):
                target_index = idx
                target_name = name

        if target_index is None:
            self.log_info(self.tr('No pending account found for keyboard selection'))
            return None

        self.log_info(self.tr('Keyboard selecting account {name} at index {idx}/{total}').format(
            name=target_name, idx=target_index, total=len(accounts)))

        for i in range(target_index):
            self.send_key('down', after_sleep=0.12)
        self.send_key('enter', after_sleep=1.5)
        return target_name

    def _select_and_login_account(self):
        if getattr(self, '_requested_accounts', None) is not None and next_requested_account(self) is None:
            return None
        current_account = None
        mouse_reset_task = self.executor.get_task_by_class(MouseResetTask)
        mouse_reset_was_enabled = mouse_reset_task.enabled if mouse_reset_task else False
        if mouse_reset_was_enabled:
            mouse_reset_task.disable()
        try:
            combo = self._login_combo()
            if combo:
                current_account = self._select_account_by_combo(combo)
                if not current_account:
                    self.log_info(self.tr('No remaining account to run; finishing multi-account daily task'))
                    return None
            # 找不到原生 ComboBox 时（如其他登录界面）走原有的 OCR + 点击流程
            max_retries = 0 if combo else 5
            for attempt in range(1, max_retries + 1):
                self.sleep(1)
                drop_down = self.find_account_drop_down()
                if drop_down:
                    self.click(drop_down, after_sleep=2)
                if self.do_find_account_drop_down():
                    self.log_error(self.tr('click drop down no effect'))
                    self.screenshot('multi')
                    continue
                # 点击目标账号，失败则键盘 fallback
                account = self.wait_until(
                    lambda: self._click_account_in_list(),
                    time_out=10, raise_if_not_found=False,
                )
                if not account:
                    if getattr(self, '_requested_accounts', None) is not None:
                        raise WaitFailedException('account_not_available: requested account was not found in the saved list')
                    # _click_account_in_list() returns None once every account the login
                    # screen offers is already in done_set.  That is the normal end of a
                    # multi-account sweep, so let run()'s while loop stop instead of
                    # raising and failing the whole run after the work is already done.
                    if self.all_accounts and all(self._is_done(name) for name in self.all_accounts):
                        self.log_info(self.tr('No remaining account to run; finishing multi-account daily task'))
                        return None
                    account = self._select_account_by_keyboard()
                    if not account:
                        # Nothing readable in the account list: keep the original failure signal.
                        raise WaitFailedException()

                self.sleep(1.5)
                current_account = self._detect_current_account_from_login()
                self.log_info(self.tr('Selected account: {selected}, displayed account: {displayed}').format(
                    selected=account, displayed=current_account))
                if self._same_account(account, current_account):
                    self.log_info(self.tr('Confirmed selected account: {account}').format(account=account))
                    break
                if attempt < max_retries:
                    self.log_info(self.tr('Account display does not match, retrying ({attempt}/{max_retries})').format(
                        attempt=attempt, max_retries=max_retries))
                else:
                    self.log_error(self.tr(
                        'Account selection failed after {max_retries} retries; {account} is still not displayed. Stopping before login'
                    ).format(max_retries=max_retries, account=account))
                    raise Exception(self.tr('Failed to switch account'))
            if current_account is None:
                raise WaitFailedException('account_selection_unconfirmed: no saved account was selected')
            # Keep login-time re-confirmation: never start daily actions when
            # the displayed account changed after selection.
            self.sleep(4)
            displayed_account = self._detect_current_account_from_login()
            if not displayed_account or not self._same_account(current_account, displayed_account):
                raise WaitFailedException('account_selection_unconfirmed: displayed saved account changed before login')
            if not getattr(self.hwnd, 'is_child_session', False):
                # Our fail-closed guard: require an explicit Login box before
                # any daily action, then delegate the click to upstream's
                # helper (OCR match or center fallback).
                texts = self.ocr()
                login_btn = self.find_boxes(texts, boundary=self.box_of_screen(0.3, 0.3, 0.7, 0.8),
                                            match=LOGIN_TEXTS)
                if not login_btn:
                    raise WaitFailedException('account_login_confirmation_unavailable: manual login or verification required; no daily actions started')
                self._click_login_button()
            # In a Windows child session the sign-in dialog is not in the capture:
            # ensure_main() -> wait_login() clicks Login once the session shows it.
            self.logged_in = False

            try:
                self.ensure_main(time_out=180)
            except TaskDisabledException:
                raise
            except Exception as error:
                raise WaitFailedException('account_login_unconfirmed: finish saved login or verification manually before retrying') from error
            self.log_info(self.tr('Login successful'))
            return displayed_account
        finally:
            if mouse_reset_was_enabled:
                mouse_reset_task.enable()

    def _click_login_button(self):
        self.sleep(4)
        texts = self.ocr()
        login_btn = self.find_boxes(texts, boundary=self.box_of_screen(0.3, 0.3, 0.7, 0.8),
                                    match=LOGIN_TEXTS)
        if login_btn:
            self.click(login_btn, after_sleep=3)
        else:
            self.click_relative(0.5, 0.568, hcenter=True, vcenter=True, after_sleep=3)

    def find_account_drop_down(self):
        return self.wait_until(self.do_find_account_drop_down, time_out=60, settle_time=2, raise_if_not_found=True)

    def do_find_account_drop_down(self) -> Box | None:
        texts = self.ocr()
        account_boxes = self.find_boxes(texts, account_pattern)
        login_boxes = self.find_boxes(texts, LOGIN_TEXTS)
        if len(account_boxes) == 1 and login_boxes:
            return account_boxes[0]
        return None


from ok import run_task
from config import config

if __name__ == "__main__":
    run_task(config, task=MultiAccountDailyTask, debug=True)
