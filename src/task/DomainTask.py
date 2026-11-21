import re


from ok import Logger, CannotFindException
from src.task.BaseCombatTask import BaseCombatTask, NotInCombatException, CharDeadException
from src.task.WWOneTimeTask import WWOneTimeTask

logger = Logger.get_logger(__name__)


class DomainTask(WWOneTimeTask, BaseCombatTask):

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.teleport_timeout = 100
        self.stamina_once = 0

    def revive_action(self):
        """副本内死亡恢复：关闭弹窗 → 退出副本 → 传最近传送点回血。"""

        # ① 关闭复活弹窗 (点按钮优先, esc 兜底, 与 BaseCombatTask 共用)
        self.close_revive_popup()

        # ② 打开退出菜单
        self.send_key('esc')
        self.sleep(1)

        # ③ 确认离开
        self.wait_click_feature('gray_confirm_exit_button',
                                relative_x=-1, raise_if_not_found=False,
                                time_out=3, click_after_delay=0.5, threshold=0.7)

        # ④ 必须确认已回到大世界队伍态后，再继续走 F2/传送流程
        if not self.wait_in_team_and_world(time_out=max(self.teleport_timeout, 120), raise_if_not_found=False):
            return False
        self.sleep(0.5)
        if self.realm_entry_at_heal_point:
            logger.info('revive_action: left realm at heal point, skip teleport')
            return True
        self.revive_at_tower_and_heal()
        return True

    def make_sure_in_world(self):
        if self.in_realm():
            self.send_key('esc', after_sleep=1)
            self.wait_click_feature('gray_confirm_exit_button', relative_x=-1, raise_if_not_found=False,
                                    time_out=3, click_after_delay=0.5, threshold=0.7, after_sleep=1)
            self.wait_in_team_and_world(time_out=self.teleport_timeout)
        else:
            self.ensure_main()

    def open_F2_book_and_get_stamina(self):
        self.openF2Book('gray_book_boss')
        return self.get_stamina()

    def farm_domain_with_recovery_loop(self, must_use, teleport_into_domain_once, max_recovery_retries=3, *, budget=None):
        """包装副本刷取循环：死亡恢复后自动从 F2 重新进入，并限制重试次数。"""
        recovery_retries = 0
        self.realm_entry_at_heal_point = False
        while True:
            if budget is not None and budget.remaining < self.stamina_once:
                return
            current, _, total = self.open_F2_book_and_get_stamina()
            if budget is not None:
                current = total = self.get_current_stamina_strict()
            if total < self.stamina_once or (budget is None and (total < must_use or (must_use == 0 and current < self.stamina_once))):
                self.log_info(self.tr('not enough stamina'), notify=True)
                self.back()
                return
            teleport_into_domain_once()
            self.sleep(1)
            finished, must_use = self.farm_in_domain(must_use=must_use, budget=budget)
            if finished:
                return
            recovery_retries += 1
            if recovery_retries >= max_recovery_retries:
                self.log_info(self.tr('farm_domain: exceeded recovery retries ({max_recovery_retries}), stop farming').format(max_recovery_retries=max_recovery_retries),
                              notify=True)
                self.make_sure_in_world()
                return
            self.log_info(self.tr('farm_domain: death recovered, re-enter from F2 book'))
            self.realm_entry_at_heal_point = True  # 恢复后站在信标上, 从 F2 直接进本
            self.sleep(1)

    def farm_in_domain(self, must_use=0, budget=None):
        """刷本循环；返回 (是否整段正常结束, 剩余 must_use)。

        第二项在死亡提前退出时仍会带上本局内已扣过的额度，供外层恢复循环继续传参。
        """
        if self.stamina_once <= 0:
            raise RuntimeError(self.tr('"self.stamina_once" must be override'))
        self.info_incr('used stamina', 0)
        while True:
            # 2026-11-21 实测：把 raise_if_not_found 固定成 True 会让「体力刚好耗尽」变成致命错误。
            # 那天第二轮进来时 current_stamina 只剩 16（back_up 369 未转换），副本入口没有 F 提示，
            # walk_until_f 直接抛 CannotFindException('cant find the f to enter')，
            # 整条 DailyTask 以 "Daily Task exception stopped" 收尾——而这一轮本来是「没体力了，正常结束」。
            # 现在改成先尝试找 F；找不到就复核体力，确认是体力不足则正常 break，否则才抛原异常。
            try:
                self.walk_until_f(time_out=4, backward_time=0, raise_if_not_found=True)
            except CannotFindException:
                # 注意：这里**不能**用 get_current_stamina_strict()。它要求 OCR 在副本界面
                # 读到唯一的 "N/240"，实测常抛 ValueError('waveplate_current_missing_or_conflicting')，
                # 反而把「体力不足正常结束」变成另一种崩溃（2026-11-21 18:05 实测）。
                # 副本界面本来就不显示体力栏，可靠的只有 budget（配置的波片上限）。
                if budget is not None and budget.remaining < self.stamina_once:
                    self.log_info(self.tr('not enough stamina'), notify=True)
                    break
                # 没有 budget 时退回宽松读数：读不到就当体力不足，不让整条日常崩掉。
                try:
                    strict = self.get_current_stamina_strict()
                except Exception:
                    strict = None
                if strict is None or strict < self.stamina_once:
                    self.log_info(self.tr('not enough stamina'), notify=True)
                    break
                # 走到这里说明预算和读数都认为「还有体力」，但副本入口确实没有 F 提示。
                # 2026-11-21 18:0x 实测：这时继续 raise 会把整条 DailyTask 打成
                # "Daily Task exception stopped"，后面领活跃度奖励/邮件/战令全部作废——
                # 一个刷本步骤失败拖垮整条日常，属于过度防护。改为记录并正常退出，
                # 让 DailyTask 继续跑后续的领奖步骤；体力分配留到下一轮。
                self.log_info(self.tr('domain entry has no F prompt; stop farming and keep the rest of the daily'),
                              notify=True)
                break
            self.pick_f()
            try:
                self.combat_once()
                self.sleep(3)
                self.walk_to_treasure()
                self.pick_f(handle_claim=False)
            except (NotInCombatException, CharDeadException):
                self.log_info(self.tr('farm_in_domain: death recovered, exiting domain'))
                self.make_sure_in_world()
                return False, must_use
            can_continue, used = self.use_stamina(once=self.stamina_once, must_use=must_use, budget=budget)
            self.info_incr('used stamina', used)
            must_use -= used
            self.sleep(4)
            if not can_continue:
                self.log_info(self.tr('used all stamina'))
                break
            self.click(0.68, 0.84, after_sleep=1)  # farm again
            if confirm := self.wait_feature(
                    ['confirm_btn_hcenter_vcenter', 'confirm_btn_highlight_hcenter_vcenter'],
                    raise_if_not_found=False,
                    threshold=0.6,
                    time_out=2):
                self.click(0.49, 0.55, after_sleep=0.5)  # 点击不再提醒
                self.click(confirm, after_sleep=0.5)
                self.wait_click_feature(
                    ['confirm_btn_hcenter_vcenter', 'confirm_btn_highlight_hcenter_vcenter'],
                    relative_x=-1, raise_if_not_found=False,
                    threshold=0.6,
                    time_out=1)
            self.wait_in_team_and_world(time_out=self.teleport_timeout)
            self.sleep(1)
        #
        self.click(0.42, 0.84, after_sleep=2)  # back to world
        self.make_sure_in_world()
        return True, must_use
