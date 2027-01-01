"""候选处理与待开奖调度器（FudaiScheduler）。

从原 FudaiEngine.run_loop 的 7 个嵌套闭包拆出为独立类：
- app 显式引用主控 FudaiEngine 实例（设备操作、持久化、策略委托方法）；
- self.pending 直接指向 app.draw_store.pending 同一列表对象（唯一事实源，原地增删同步落盘）；
- self.stats / self.state 指向主循环的统计字典与计时状态字典。
"""
import random
import re
import time
from datetime import datetime, timedelta
import numpy as np
from runtime_store import room_key_matches, same_fudai_identity, same_fudai_prize_timing
from scheduler_policy import can_start_new_candidate, can_open_candidate_during_pending


def _profile_val(app, key, default):
    """从 app.profile（dict）取坐标/阈值；测试里的 Mock app 或 profile 缺失时回退默认值。"""
    profile = getattr(app, 'profile', None)
    if isinstance(profile, dict) and key in profile:
        return profile[key]
    return default


def _close_point(app, fallback_key, default, context=''):
    """关闭/确认按钮坐标：优先用 app.locate_close_button 的 OCR 找框结果，找不到/异常回退 profile 固定点。
    返回 (x, y)；点击仍由调用方走 safe_click_point 安全网关。"""
    fx, fy = _profile_val(app, fallback_key, default)
    locator = getattr(app, 'locate_close_button', None)
    if callable(locator):
        try:
            hit = locator((fx, fy), context=context or fallback_key)
        except Exception:
            hit = None
        if isinstance(hit, dict):
            try:
                return int(hit['x']), int(hit['y'])
            except (KeyError, TypeError, ValueError):
                pass
    return fx, fy


def _risk_pos(app, key, default):
    """正数风险配置：缺失/None/≤0 一律回退默认值（如 max_countdown_sec=0 会让所有倒计时读数被拒）。"""
    try:
        val = float(app._risk(key, default))
    except (TypeError, ValueError):
        return float(default)
    return val if val > 0 else float(default)

class FudaiScheduler:

    def __init__(self, app):
        self.app = app
        self.pending = app.draw_store.pending
        self.stats = None
        self.state = None

    def initialize(self, device_id):
        """初始化设备参数与屏幕布局（自动读取分辨率/密度/系统栏；1080×2160 走已验证预设，其余按锚点+dp 换算）与 runtime_state"""
        app = self.app
        app.device_id = device_id
        metrics = app.operation.screen_metrics(device_id)
        app.apply_screen_metrics(metrics)
        app.y_pianyi = 0
        app.load_runtime_state()
        return {'wait_times': 0, 'swipe_times': 0, 'fudai_not_open_times': 0}

    def handle_night_time(self, current_hour, stats=None, state=None):
        """夜间停跑（读取 risk_control.night_sleep，默认 1~7 点；测试可临时把 enabled 改 false）。
                进入停跑前，开奖时间在宽限窗口内的待开奖先处理完，避免差几分钟开奖被直接记 unknown。"""
        app = self.app
        night = app._risk('night_sleep', {'enabled': True, 'start_hour': 1, 'end_hour': 7})
        if not isinstance(night, dict) or not night.get('enabled', True):
            return False
        start = int(night.get('start_hour', 1))
        end = int(night.get('end_hour', 7))
        if start < end:
            in_night = start <= current_hour < end
        else:
            in_night = current_hour >= start or current_hour < end
        if not in_night:
            return False
        print(f'夜间停跑已开启：当前 {current_hour} 点在 {start}:00-{end}:00 休息区间，暂停挂机')
        try:
            grace = float(app._risk('night_pending_grace_sec', 300) or 0)
            after = float(app._risk('draw_poll_after_sec', 30))
            now_ts = time.time()
            grace_items = [p for p in list(app.draw_store.pending) if now_ts - 30 <= float(p.get('draw_ts') or 0) <= now_ts + grace]
            if grace_items and stats is not None and (state is not None):
                deadline = min((float(p.get('draw_ts') or 0) for p in grace_items)) + after + 20
                print(f"夜间停跑前有 {len(grace_items)} 个即将开奖的待开奖，先处理到 {datetime.fromtimestamp(deadline).strftime('%H:%M:%S')} 再停")
                while time.time() < deadline and app.draw_store.pending:
                    self.poll_pending(app.draw_store.pending, stats, state, current_hour)
        except Exception as exc:
            print(f'夜间停跑前开奖宽限处理异常（忽略，直接停跑）：{exc!r}')
        for item in list(app.draw_store.pending):
            app.complete_pending(item, 'unknown', '夜间硬停，未自动核对开奖结果', '', time.time())
        app.publish_ui(run_status='night_stop', force=True)
        try:
            app.operation.force_stop_app(app.device_id)
        except Exception as e:
            print(f'夜间关闭抖音异常（忽略）：{e}')
        now = datetime.now()
        target = now.replace(hour=end % 24, minute=0, second=0, microsecond=0)
        if target <= now:
            target = target + timedelta(days=1)
        wait_sec = max(1, int((target - now).total_seconds()))
        print(f'夜间停跑等待 {wait_sec} 秒（约 {wait_sec / 3600:.1f} 小时）至 {end}:00 后恢复')
        remaining_wait = wait_sec
        while remaining_wait > 0:
            chunk = min(30, remaining_wait)
            time.sleep(chunk)
            remaining_wait -= chunk
            app.publish_ui(run_status='night_stop', force=True)
        try:
            app.operation.launch_app(app.device_id)
            app.operation.wait(6)
            app.recover_to_live_room()
        except Exception as e:
            print(f'夜间停跑结束恢复抖音异常：{e}')
        return True

    def apply_draw_result(self, result, pending_item, stats):
        """明确结果才结算；先保存/通知，再单次关闭并复查。未识别不等于未中奖。"""
        app = self.app
        app._wide_result_scan_enabled = True
        ftype = pending_item.get('type', 'normal')
        app.super_fudai = ftype == 'super'
        app.tuangou_fudai = ftype == 'tuangou'
        if result == 3:
            print('开奖结果交互按钮未知，等待5秒后继续轮询')
            app.operation.wait(5)
            return False
        first_screenshot = app.save_result_screenshot(pending_item.get('draw_id'))
        first_title = getattr(app, '_last_result_title_text', '') or getattr(app, '_last_result_ocr_text', '')
        print(f'识别到开奖结果：{result!r}（{str(first_title)[:50]}），短延迟后复核（首次截图已留证）')
        app.operation.wait(1.0)
        observed_at = time.time()
        result2 = app.read_draw_result()
        popup_already_gone = False
        if not result2:
            if result in (1, 'new_no_award', 2):
                print('二次复核时未中奖弹窗已自动消失，采信首次明确结果（首次截图作为凭证）')
                result2 = result
                popup_already_gone = True
            else:
                print('二次确认时弹窗消失（非明确未中奖首证），不结算中奖，继续观察')
                return False
        if observed_at < float(pending_item.get('draw_ts') or 0) - 30:
            print('结果截图时间早于开奖窗口，拒绝作为本福袋证据')
            return False
        if result2 in (1, 'new_no_award', 2):
            screenshot = first_screenshot if popup_already_gone else app.save_result_screenshot(pending_item.get('draw_id'))
            second_title = getattr(app, '_last_result_title_text', '')
            evidence_title = second_title or first_title
            reason = '明确识别到未中奖（%s）' % (('标题：' + str(evidence_title))[:80] if evidence_title else str(getattr(app, '_last_result_ocr_text', ''))[:80])
            if popup_already_gone:
                reason += '；复核前弹窗已自动消失，采用首次截图'
            app.complete_pending(pending_item, 'no_award', reason, screenshot, observed_at)
            if popup_already_gone:
                return True
            print('未中奖：只关闭结果弹窗，不点击优惠券或领取按钮')
            # 先登记“已结算但弹窗仍待关闭”：若随后关闭失败/校验异常，poll_pending 会优先清掉这个滞留弹窗，避免被误算到下一条待开奖
            app._unclosed_result = {'ts': time.time(), 'kind': result2, 'ftype': ftype}
            if result2 == 2:
                app.operation.press_back(app.device_id)
            elif result2 == 'new_no_award' or ftype == 'super':
                nx, ny = _close_point(app, 'super_no_award_ok_point', (540, 1234), context='no_award_ok')
                app.safe_click_point(nx, ny, action='close_result', context='no_award_ok')
            else:
                nx, ny = _close_point(app, 'no_award_x_close_point', (540, 1508), context='no_award_x')
                app.safe_click_point(nx, ny, action='close_result', context='no_award_x')
            app.operation.wait(2)
            if app.read_draw_result() in (1, 'new_no_award', 2):
                print('结果弹窗关闭后仍存在，不再盲点；交由危险弹窗流程处理')
                app.save_fail_snapshot('result_close_verify')
            else:
                app._unclosed_result = None
            return True
        if result2 in ('tuangou_win', 'win_dialog') or (isinstance(result2, int) and (not isinstance(result2, bool)) and (result2 > 3)):
            status = 'tuangou_win' if result2 == 'tuangou_win' else 'win'
            screenshot = app.save_result_screenshot(pending_item.get('draw_id'))
            evidence = '明确中奖标题；仅截图，未领取/购买/提现'
            app.complete_pending(pending_item, status, evidence, screenshot, observed_at)
            app._unclosed_result = {'ts': time.time(), 'kind': result2, 'ftype': ftype}
            if result2 == 'tuangou_win':
                print('获得团购中奖/购买资格：不点击立即购买，只点已识别的关闭 X')
                tx, ty = _close_point(app, 'tuangou_win_close_point', (540, 1458), context='tuangou_win_close')
                app.safe_click_point(tx, ty, action='close_result', context='tuangou_win_close')
            elif result2 == 'win_dialog':
                print('中奖：只关闭弹窗，不领取')
                if ftype == 'super':
                    wx, wy = _close_point(app, 'super_win_close_point', (532, 1588), context='win_dialog_close')
                else:
                    wx, wy = _close_point(app, 'normal_win_close_point', (540, 1515), context='win_dialog_close')
                app.safe_click_point(wx, wy, action='close_result', context='win_dialog_close')
            else:
                app.close_reward_dialog(result2)
            app.operation.wait(2)
            remaining = app.read_draw_result()
            if remaining and remaining != 3:
                print('中奖弹窗未确认关闭，记录已保留；不再盲点主按钮')
                app.save_fail_snapshot('win_close_verify')
            else:
                app._unclosed_result = None
            return True
        print(f'开奖结果 {result2!r} 暂未处理，继续轮询')
        return False

    def _stale_result_marker(self):
        """返回“已结算但没关掉的结果弹窗”标记（120 秒内有效）；没有/已过期返回 None。"""
        marker = getattr(self.app, '_unclosed_result', None)
        if not isinstance(marker, dict):
            return None
        try:
            ts = float(marker.get('ts') or 0)
        except (TypeError, ValueError):
            return None
        if time.time() - ts >= 120:
            self.app._unclosed_result = None
            return None
        return marker

    def close_stale_result_popup(self, res, marker):
        """只关闭滞留的结果弹窗（该弹窗对应的记录已结算），不结算到任何待开奖记录。"""
        app = self.app
        kind = marker.get('kind')
        ftype = marker.get('ftype', 'normal')
        if res == 'tuangou_win' or kind == 'tuangou_win':
            sx, sy = _close_point(app, 'tuangou_win_close_point', (540, 1458), context='stale_tuangou_win_close')
            app.safe_click_point(sx, sy, action='close_result', context='stale_tuangou_win_close')
        elif res == 'win_dialog' or kind == 'win_dialog':
            if ftype == 'super':
                sx, sy = _close_point(app, 'super_win_close_point', (532, 1588), context='stale_win_dialog_close')
            else:
                sx, sy = _close_point(app, 'normal_win_close_point', (540, 1515), context='stale_win_dialog_close')
            app.safe_click_point(sx, sy, action='close_result', context='stale_win_dialog_close')
        elif res == 2:
            app.operation.press_back(app.device_id)
        elif res == 'new_no_award' or kind == 'new_no_award' or ftype == 'super':
            sx, sy = _close_point(app, 'super_no_award_ok_point', (540, 1234), context='stale_no_award_ok')
            app.safe_click_point(sx, sy, action='close_result', context='stale_no_award_ok')
        elif res in (1,) or kind in (1,):
            sx, sy = _close_point(app, 'no_award_x_close_point', (540, 1508), context='stale_no_award_x')
            app.safe_click_point(sx, sy, action='close_result', context='stale_no_award_x')
        else:
            print(f'滞留弹窗结果 {res!r} 无对应关闭点，按一次返回键尝试关闭')
            app.operation.press_back(app.device_id)

    def _match_pending_by_avatar(self, identity, time_tolerance=20):
        """房间名 OCR 抖动时的二次身份兜底：奖品/类型/开奖时间一致 + 头像签名一致 → 认作同一条待开奖，避免重复登记。"""
        app = self.app
        try:
            cur_sig = app.capture_avatar_signature()
        except Exception:
            cur_sig = None
        if cur_sig is None:
            return None
        for p in self.pending:
            if not same_fudai_prize_timing(p, identity, time_tolerance=time_tolerance):
                continue
            rec_sig = p.get('avatar_sig')
            if rec_sig is None:
                continue
            try:
                arr = np.asarray(rec_sig, dtype=np.float32)
                if arr.shape != cur_sig.shape:
                    continue
                if float(np.mean(np.abs(cur_sig - arr))) < 25.0:
                    print('按 奖品+开奖时间+头像签名 匹配到历史待开奖（房间名 OCR 抖动兜底），不重复登记')
                    return p
            except Exception:
                continue
        return None

    def process_candidate(self, x, stats, current_hour):
        """打开并评估一个候选福袋槽位；通过后参与并加入待开奖调度（不再长睡阻塞其他槽位）"""
        app = self.app
        stats['wait_times'] = 0
        app._fanclub_draw_spent = 0
        app._attend_already_participated = False
        meta = app.get_candidate_meta(x)
        preexisting = meta.get('kind') == 'participated'
        cand_secs = meta.get('seconds')
        slot = app.slot_from_x(x)
        app._current_candidate_slot = slot
        app._current_candidate_tap = None
        app.refresh_room_identity()
        if app.risk_config.get('debug_dry_run', False):
            print(f'[debug_dry_run] 检测到第{slot + 1}槽位福袋，不执行点击')
            app.ignore_fudai_x(x, cand_secs or 60, 'dry_run')
            return 'dry'
        potential_history = any((p.get('slot') == slot and room_key_matches(p.get('room_key'), app.current_room.get('key')) and (not cand_secs or abs(float(p.get('draw_ts') or 0) - (time.time() + cand_secs)) <= 30) for p in self.pending))
        if not app.can_join_today() and (not preexisting) and (not potential_history):
            limit = app.risk_config.get('daily_join_limit', 20)
            print(f'已达到每日参与上限 {limit}，不处理新福袋；历史已参与福袋仍可恢复')
            app.bump_stat('skipped_limit')
            app.ignore_fudai_x(x, cand_secs or 120, '每日上限')
            app.operation.wait(15)
            return 'limit'
        if not preexisting and (not potential_history):
            rs0 = app._get_room_stats()
            ok_room, why_room = can_start_new_candidate(rs0.get('joins', 0), time.time() - float(rs0.get('enter_ts', time.time()) or time.time()), app._risk('max_joins_per_room', 2), app._risk('room_max_dwell_min', 15))
            if not ok_room:
                print(f'{why_room}，不接新福袋')
                return 'room_quota'
        if app.should_random_skip(preexisting):
            secs = cand_secs if cand_secs else 90
            ign = min(secs, float(app._risk('random_skip_ignore_sec', 30)))
            print(f"随机跳过本次福袋（skip_rate={app._risk('skip_rate', 0.15)}），仅忽略 {int(ign)} 秒后再看")
            app.ignore_fudai_x(x, ign, '随机跳过')
            app.bump_stat('skipped_random')
            return 'skipped'
        if app.risk_config.get('enabled', True):
            react_range = app._risk('reaction_delay_sec', [2, 8])
            try:
                react = random.uniform(float(react_range[0]), float(react_range[1]))
            except Exception:
                react = random.uniform(2, 8)
            print(f'发现第{slot + 1}槽位福袋，随机反应延迟 {react:.1f} 秒后重新确认')
            time.sleep(react)
            if not app.fudai_slot_still_present(x):
                print('延迟后重新截图确认：福袋已消失，放弃本次')
                return 'gone'
        app.bump_stat('detected')
        tap_x = int(meta.get('tap_x') or x)
        tap_y = int(meta.get('tap_y') or _profile_val(app, 'icon_tap_y', 335))
        app._current_candidate_tap = (tap_x, tap_y)
        app.operation.tap(app.device_id, tap_x, tap_y, action='open_fudai')
        print(f'点击打开福袋图标（原始中心像素 {tap_x}, {tap_y}）')
        app.operation.wait(2.5)
        app.operation.capture_screen(app.device_id)
        shot_ts = time.time()
        panel_info = app.parse_open_fudai_panel()
        if panel_info.get('kind') == 'red_packet' or not panel_info.get('is_panel'):
            print('打开后确认不是福袋面板（是主播红包或活动挂件弹窗），安全关闭并忽略该图标位置180秒')
            app.close_any_fudai_dialog(panel_info)
            app.ignore_fudai_x(tap_x, 180, '非福袋图标(红包/活动挂件)')
            return 'non_fudai'
        if not (panel_info.get('time_text') or '').strip() and (not any((k in (panel_info.get('full_text') or '') for k in ('福袋', '倒计时', '参与条件', '参与任务')))):
            print('打开后面板既无倒计时也无“福袋”字样（疑似活动挂件/红包），安全关闭并忽略该图标位置180秒')
            app.close_any_fudai_dialog(panel_info)
            app.ignore_fudai_x(tap_x, 180, '非福袋面板(无福袋无倒计时)')
            return 'non_fudai'
        fudai_content_text = panel_info.get('content_text') or ''
        time_text = panel_info.get('time_text') or ''
        app.super_fudai = panel_info.get('kind') == 'super'
        app.tuangou_fudai = panel_info.get('kind') == 'tuangou'
        app._last_detail_prize_text = panel_info.get('prize_raw') or ''
        app._panel_expected_comment = panel_info.get('expected_comment') or ''
        countdown_result = app.operation.parse_countdown(time_text, shot_ts, max_seconds=_risk_pos(app, 'max_countdown_sec', 3600)) if time_text else False
        if not countdown_result:
            print('详情面板已打开但倒计时首次未读清，2秒后重试一次（不重复点图标）')
            app.operation.wait(2)
            app.operation.capture_screen(app.device_id)
            shot_ts = time.time()
            panel_info2 = app.parse_open_fudai_panel()
            if panel_info2.get('is_panel'):
                panel_info = panel_info2
                fudai_content_text = panel_info.get('content_text') or fudai_content_text
                time_text = panel_info.get('time_text') or ''
                app.super_fudai = panel_info.get('kind') == 'super'
                app.tuangou_fudai = panel_info.get('kind') == 'tuangou'
                app._last_detail_prize_text = panel_info.get('prize_raw') or app._last_detail_prize_text
                app._panel_expected_comment = panel_info.get('expected_comment') or app._panel_expected_comment
                countdown_result = app.operation.parse_countdown(time_text, shot_ts, max_seconds=_risk_pos(app, 'max_countdown_sec', 3600)) if time_text else False
            if not countdown_result and (not (panel_info.get('time_text') or '').strip()) and (not any((k in (panel_info.get('full_text') or '') for k in ('福袋', '倒计时', '参与条件', '参与任务')))):
                print('重试后面板仍无倒计时/福袋信息（疑似活动挂件/红包），安全关闭并忽略180秒')
                app.close_any_fudai_dialog(panel_info)
                app.ignore_fudai_x(tap_x, 180, '非福袋面板(无福袋无倒计时)')
                return 'non_fudai'
        if not countdown_result:
            print('倒计时连续解析失败，保存失败现场并安全关闭面板')
            app.save_fail_snapshot('countdown_parse')
            app.close_any_fudai_dialog(panel_info)
            app.ignore_fudai_x(tap_x, 60, '倒计时解析失败')
            app.bump_stat('join_failed')
            return 'error'
        lastsecond, future_timestamp = countdown_result
        stats['fudai_not_open_times'] = 0
        if app.tuangou_fudai:
            ftype = 'tuangou'
        elif app.super_fudai:
            ftype = 'super'
        else:
            ftype = 'normal'
        print(f'解析福袋类型：{ftype}，剩余 {lastsecond} 秒')
        prize_source = (getattr(app, '_last_detail_prize_text', '') or fudai_content_text or '').strip()
        identity = {'room_key': app.current_room.get('key'), 'room_name': app.current_room.get('name'), 'slot': slot, 'x': x, 'draw_ts': future_timestamp, 'last_seconds': lastsecond, 'type': ftype, 'prize': app.display_prize(prize_source, ftype), 'prize_raw': prize_source, 'task_text': fudai_content_text or '', 'prize_class': panel_info.get('prize_class'), 'joined_count': panel_info.get('joined_count'), 'prize_count': panel_info.get('prize_count'), 'total_diamonds': panel_info.get('total_diamonds'), 'per_unit_diamond': panel_info.get('per_unit_diamond')}
        existing = next((p for p in self.pending if same_fudai_identity(p, identity, time_tolerance=20)), None)
        if existing is None:
            existing = self._match_pending_by_avatar(identity, time_tolerance=20)
        if existing is not None:
            print('识别到历史待开奖，只验证参与状态，不再发送评论，也不受每日上限影响')
            app._expected_comment = existing.get('expected_comment', '')
            status = app.verify_participation()
            app.draw_store.update_participation(existing.get('draw_id'), status, getattr(app, '_participation_evidence', ''))
            if app.is_fudai_panel_open():
                app.close_panel_outside()
            app.ignore_fudai_x(x, max(30, lastsecond + 20), '历史待开奖')
            app.publish_ui(force=True)
            return 'joined' if status == 'joined' else 'suspected'
        btn_now = panel_info.get('btn_text') or ''
        btn_now_norm = re.sub('\\s+', '', btn_now)
        already_on_panel = btn_now_norm in ('已参与', '参与成功', '等待开奖', '已加入粉丝团') or '参与成功' in btn_now_norm or '任务已完成' in (panel_info.get('tasks_text') or '')
        if preexisting or already_on_panel:
            print('详情显示历史已参与（含居中已参与卡片）：不重复评论点击，直接登记待开奖跟踪')
            app._attend_action_sent = True
            app._participation_evidence = f"福袋面板按钮明确显示“{btn_now or '已参与'}”"
            status = 'joined'
            identity.update({'participation_status': status, 'participation_evidence': app._participation_evidence, 'expected_comment': app._panel_expected_comment, 'joined_at': time.time(), 'last_monitor': 0, 'monitor_interval': app._rand_range('monitor_wait_interval_sec', [10, 20])})
            app.register_pending(identity)
            app.close_any_fudai_dialog(panel_info)
            app.ignore_fudai_x(tap_x, lastsecond + 20, '已参与待开奖')
            app.bump_stat('joined')
            if isinstance(self.state, dict):
                self.state['no_fudai_since'] = time.time()
            print(f"已登记历史已参与福袋到待开奖：预计 {datetime.fromtimestamp(future_timestamp).strftime('%H:%M:%S')} 开奖")
            return 'joined'
        if potential_history and not preexisting:
            # potential_history 只是“可能是历史待开奖”的猜测：确认不是历史记录（existing / 已参与面板均未命中）后，
            # 必须补回顶部被跳过的同房配额/驻留检查，防止满配额房间再开新福袋
            rs_chk = app._get_room_stats()
            ok_room_chk, why_room_chk = can_start_new_candidate(rs_chk.get('joins', 0), time.time() - float(rs_chk.get('enter_ts', time.time()) or time.time()), app._risk('max_joins_per_room', 2), app._risk('room_max_dwell_min', 15))
            if not ok_room_chk:
                print(f'{why_room_chk}，不接新福袋（按历史待开奖候选打开面板核对后确认不是已参与福袋）')
                app.close_panel_outside()
                app.ignore_fudai_x(x, lastsecond, '同房配额已满')
                return 'room_quota'
        if not app.can_join_today():
            print('达到每日上限，且未匹配到历史待开奖；关闭详情，不参与')
            app.close_panel_outside()
            app.ignore_fudai_x(x, lastsecond, '每日上限')
            app.bump_stat('skipped_limit')
            return 'limit'
        enabled_key = {'normal': 'normal_fudai', 'super': 'super_fudai', 'tuangou': 'tuangou_fudai'}[ftype]
        enabled = app.risk_config.get(enabled_key, ftype != 'tuangou')
        if not enabled:
            reason = '团购福袋默认关闭' if ftype == 'tuangou' else f'{ftype}福袋配置关闭'
            print(f'{reason}，关闭详情并忽略第{slot + 1}槽位到开奖后')
            app.set_action('跳过：' + reason)
            app.close_panel_outside()
            app.ignore_fudai_x(x, lastsecond, reason)
            app.bump_stat('skipped_tuangou' if ftype == 'tuangou' else 'skipped_type')
            return 'skip'
        policy_act, policy_code, policy_reason = app.evaluate_prize_policy(panel_info, ftype, lastsecond)
        if policy_act == 'skip':
            app.set_action('跳过：' + policy_reason[:40])
            print(f'奖池/任务策略跳过（{policy_code}）：{policy_reason}；奖品={prize_source}；条件={fudai_content_text}')
            app.close_any_fudai_dialog(panel_info)
            if policy_code == 'skipped_content':
                ignore_s = min(float(lastsecond or 60), 600)
            elif policy_code == 'skipped_condition' and '看播任务要求' in policy_reason:
                ignore_s = float(lastsecond or 60)
            elif policy_code == 'skipped_time':
                ignore_s = float(lastsecond or 45)
            else:
                ignore_s = min(float(lastsecond or 45), 120)
            app.ignore_fudai_x(x, max(30, ignore_s), f'{policy_code}:{policy_reason[:18]}')
            app.bump_stat(policy_code if policy_code in ('skipped_condition', 'skipped_content', 'skipped_time') else 'skipped_condition')
            return 'skip'
        if policy_act == 'wait':
            app.set_action('暂不锁房：' + policy_reason[:34])
            cap_map = {'physical': 'physical_max_remaining_sec', 'diamond': 'diamond_max_remaining_sec', 'unknown': 'unknown_max_remaining_sec'}
            cap_key = cap_map.get(panel_info.get('prize_class'), 'unknown_max_remaining_sec')
            cap = float(app._risk(cap_key, 300))
            ignore_s = max(20, float(lastsecond) - cap - 5)
            print(f'{policy_reason}：暂不锁房，仅忽略 {int(ignore_s)} 秒（倒计时至 {int(cap)}s 内可重新评估）')
            app.close_any_fudai_dialog(panel_info)
            app.ignore_fudai_x(x, ignore_s, policy_code)
            app.bump_stat('skipped_time')
            return 'skip'
        print(f"奖池准入通过：{policy_reason}；任务跳过复核={panel_info.get('prize_class')}")
        min_rem = app.required_min_remaining(ftype, fudai_content_text)
        if lastsecond < min_rem:
            print(f'{ftype}福袋剩余 {lastsecond}s < 最低门槛 {min_rem:.0f}s，不参与并关闭')
            app.close_panel_outside()
            app.ignore_fudai_x(x, lastsecond, '剩余时间不足')
            app.bump_stat('skipped_time')
            return 'skip'
        identity['before_screenshot'] = app.save_action_screenshot()
        attend_result = app.join_bag(lastsecond)
        participation = getattr(app, '_attend_status', 'unknown')
        if attend_result == 'skip' or participation == 'not_joined':
            print('本次未参与：条件不满足或没有明确参与动作，关闭并短暂忽略后重试')
            if app.is_fudai_panel_open():
                app.close_panel_outside()
            retry_sec = min(lastsecond or 45, 45 if attend_result == 'skip' else 90)
            app.ignore_fudai_x(x, retry_sec, '未参与待重试')
            app.bump_stat('skipped_condition' if attend_result == 'skip' else 'join_failed')
            return 'skip' if attend_result == 'skip' else 'fail'
        if participation not in ('joined', 'suspected'):
            print('参与状态无法确认，不再点击；为防漏开奖按疑似参与记录')
            participation = 'suspected'
        already_participated = preexisting or getattr(app, '_attend_already_participated', False)
        if not already_participated:
            app.inc_daily_join()
            rs = app._get_room_stats()
            rs['joins'] = int(rs.get('joins', 0) or 0) + 1
            if participation == 'joined':
                app.bump_stat('joined')
            else:
                app.bump_stat('suspected_join')
        else:
            print('该福袋此前已参与，不计入今日新参与次数')
        app.ignore_fudai_x(x, lastsecond + 20, '已参与/疑似参与待开奖')
        identity.update({'participation_status': participation, 'participation_evidence': getattr(app, '_participation_evidence', ''), 'expected_comment': getattr(app, '_expected_comment', ''), 'joined_at': time.time(), 'last_monitor': 0, 'monitor_interval': app._rand_range('monitor_wait_interval_sec', [10, 20])})
        saved = app.register_pending(identity)
        if isinstance(self.state, dict):
            self.state['no_fudai_since'] = time.time()
            self.state['next_switch_wait'] = app._rand_range('switch_room_after_no_fudai_min', [0.8, 1.2]) * 60
        print(f"已进入待开奖调度：{saved.get('room_name')}[{ftype}]，预计 {datetime.fromtimestamp(future_timestamp).strftime('%H:%M:%S')} 开奖，当前共 {len(self.pending)} 个待开奖，状态={participation}")
        return participation

    def poll_pending(self, pending_list, stats, state, current_hour):
        """事件调度：开奖窗口内对所有到点记录独立检查（先看结果弹窗，再做房间三态校验），
                等待期继续监控新福袋/校准倒计时。修复两条问题：
                1) 旧逻辑先验房再看弹窗，弹窗/动画遮罩导致房间 OCR 失败，整段窗口空转；
                2) 旧逻辑只处理最早一条，同时开奖的第二条被饿死。"""
        app = self.app
        if not pending_list:
            return True
        marker = self._stale_result_marker()
        if marker is not None:
            stale_res = app.read_draw_result()
            if stale_res == 3:
                app.operation.wait(5)
                return True
            if stale_res:
                print('检测到已结算但未关闭的滞留结果弹窗，优先安全关闭（不结算到当前待开奖记录）')
                self.close_stale_result_popup(stale_res, marker)
                app.operation.wait(2)
                if not app.read_draw_result():
                    app._unclosed_result = None
                return True
            app._unclosed_result = None
        pending_list.sort(key=lambda d: d.get('draw_ts', 0))
        now = time.time()
        before = float(app._risk('draw_poll_before_sec', 25))
        after = float(app._risk('draw_poll_after_sec', 30))
        window_items = [p for p in list(pending_list) if now >= float(p.get('draw_ts') or 0) - before]
        if window_items:
            app.set_action('已进入开奖窗口，盯结果弹窗中')
            # 宽区兜底只在“已接近/超过最早开奖时间”后才启用：开奖前 25 秒窗口里不扫大区，
            # 避免把直播画面里旧的“未中奖/恭喜获得”文字误当本次结果，也省掉开奖前每轮额外 OCR
            earliest_draw = min(float(p.get('draw_ts') or 0) for p in window_items)
            app._wide_result_scan_enabled = time.time() >= earliest_draw - 3.0
            # 混型窗口（普通/超级/团购同时到点）：按窗口内出现过的类型依次设裁剪参数探测；
            # 单类型窗口只探测一次（与旧行为一致）；命中后优先把结果结算给同类型的待开奖记录
            types_in_window = []
            for p in window_items:
                t = p.get('type', 'normal')
                if t not in types_in_window:
                    types_in_window.append(t)
            result = False
            result_type = None
            for t in types_in_window:
                app.super_fudai = t == 'super'
                app.tuangou_fudai = t == 'tuangou'
                result = app.read_draw_result()
                if result:
                    result_type = t
                    break
            if result == 3:
                app.operation.wait(5)
                return True
            if result:
                target = None
                target_cls = None
                candidates_order = [p for p in window_items if p.get('type', 'normal') == result_type] + [p for p in window_items if p.get('type', 'normal') != result_type]
                for p in candidates_order:
                    cls = app.classify_room_match(p)
                    if cls != 'mismatch':
                        target, target_cls = (p, cls)
                        break
                if target is not None:
                    if target_cls == 'uncertain':
                        print('房间身份暂时无法确认（疑似弹窗/动画遮罩影响 OCR/头像），按同房间处理结果弹窗')
                    handled = self.apply_draw_result(result, target, stats)
                    if handled:
                        print(f'本次开奖处理完成，剩余待开奖 {len(pending_list)} 个')
                        if not pending_list:
                            app.operation.human_pause(8, 20)
                    return True
                print('检测到结果弹窗，但窗口内记录均判定为明确换房，暂不结算（继续观察到窗口结束）')
            expired_any = False
            for p in list(window_items):
                if p not in pending_list:
                    continue
                if now > float(p.get('draw_ts') or 0) + after + 15:
                    cls = app.classify_room_match(p)
                    if cls == 'mismatch':
                        reason = '开奖时已不在原直播间，无法确认结果'
                    else:
                        reason = '开奖窗口超时，未获得明确中奖/未中奖标题'
                    print(f'开奖窗口超时未识别到明确结果（{reason}），记录为结果未确认')
                    app.save_fail_snapshot('draw_timeout')
                    app.complete_pending(p, 'unknown', reason, '', time.time())
                    app.ignore_fudai_slot(p.get('slot', 0), 40, '开奖窗口超时')
                    expired_any = True
            if not expired_any:
                app.publish_ui(force=False)
                app.operation.wait(0.5)
            return True
        p = pending_list[0]
        app.super_fudai = p.get('type') == 'super'
        app.tuangou_fudai = p.get('type') == 'tuangou'
        rs_w = app._get_room_stats()
        app.set_action('等待开奖中（约 %d 秒后，同房已抽 %d 次）' % (max(0, int(float(p.get('draw_ts') or 0) - now)), int(rs_w.get('joins', 0) or 0)))
        if now - p.get('last_monitor', 0) >= p.get('monitor_interval', 15):
            p['last_monitor'] = now
            print(f"等待第{p.get('slot', 0) + 1}槽位福袋开奖中（约 {int(float(p.get('draw_ts') or 0) - now)} 秒后），检查直播间与新福袋")
            app.operation.capture_screen(app.device_id)
            shot_ts = time.time()
            app.refresh_room_identity()
            if app.classify_room_match(p) == 'mismatch':
                print('等待开奖期间检测到房间变化，保留记录但不读取其他房间结果')
                app.publish_ui(force=True)
                app.operation.wait(5)
                return True
            if not app.check_in_live_room():
                print('等待开奖期间不在直播间，执行恢复（不切房，不放弃待开奖）')
                app.recover_to_live_room()
                return True
            app.do_random_like_if_needed(state)
            app.purge_fudai_ignore()
            cands = app._get_fudai_candidates_by_ocr()
            app.calibrate_pending_draw(p, cands, shot_ts)
            app.last_active_candidates = cands
            active = [c for c in cands if not app.is_candidate_ignored(c) and (not any((abs(c['tap_x'] - p0.get('x', -999)) < 60 for p0 in pending_list)))]
            min_draw_left = min((float(p0.get('draw_ts') or 0) - time.time() for p0 in pending_list))
            rs_p = app._get_room_stats()
            can_open_new, why_no_new = can_open_candidate_during_pending(min_draw_left, 45, rs_p.get('joins', 0), time.time() - float(rs_p.get('enter_ts', time.time()) or time.time()), app._risk('max_joins_per_room', 2), app._risk('room_max_dwell_min', 15))
            if active and can_open_new:
                if app.can_join_today():
                    print('等待开奖期间发现其他槽位新福袋，尝试处理')
                    self.process_candidate(active[0]['x'], stats, current_hour)
                else:
                    print('等待开奖期间发现新福袋，但已达每日参与上限，不处理')
            elif active and (not can_open_new):
                print(f'等待开奖期间不接新福袋：{why_no_new}')
            return True
        app.operation.wait(2)
        return True

    def confirm_can_switch_before_swipe(self, stats, state, current_hour):
        """划走前最后复核：放开旧忽略名单，确认可见候选均明确不符合条件或确实没有福袋。
    
                防自锁优先规则：若本房间已达新参与次数上限或驻留超时，直接放行切房，不再复核拉新福袋。
                （调用点均在 pending_draws 为空时，故不会丢掉正在等开奖的记录。）
                """
        app = self.app
        rs_sw = app._get_room_stats()
        ok_room_sw, why_room_sw = can_start_new_candidate(rs_sw.get('joins', 0), time.time() - float(rs_sw.get('enter_ts', time.time()) or time.time()), app._risk('max_joins_per_room', 2), app._risk('room_max_dwell_min', 15))
        if not ok_room_sw:
            print(f'{why_room_sw}，跳过复核直接切房')
            return True
        print('=== 切房前资格复核：确认当前房间确实没有符合条件的福袋 ===')
        if app.dismiss_blocking_live_overlays(allow_result_close=not bool(self.pending)):
            state['no_fudai_since'] = time.time()
            return False
        app.operation.capture_screen(app.device_id)
        app.fudai_ignore.clear()
        if hasattr(app, 'fudai_ignore_pos'):
            app.fudai_ignore_pos.clear()
        app._in_preswitch_check = True
        try:
            checked_any = False
            for _ in range(3):
                cands = app._get_fudai_candidates_by_ocr()
                app.last_active_candidates = cands
                todo = [c for c in cands if not app.is_candidate_ignored(c)]
                if not todo:
                    if not checked_any:
                        print('切房前复核：确认页面没有福袋图标候选，可以切房')
                    break
                checked_any = True
                target = todo[0]
                print(f"切房前复核第 {target['slot'] + 1} 槽位候选（图标文本：{target.get('text', '')}）")
                res = self.process_candidate(target['x'], stats, current_hour)
                print(f'切房前复核结果：{res}')
                if res == 'non_fudai':
                    print('切房前复核：该图标实际为红包/活动挂件而非福袋，已忽略，不计为福袋候选')
                    continue
                if res in ('joined', 'suspected'):
                    print('切房前复核已成功参与：留在本房间等待开奖，取消本次切房')
                    state['first_uncertain_ts'] = 0
                    return False
                if res in ('error', 'unknown', 'limit', 'fail'):
                    first_uncertain = float(state.get('first_uncertain_ts') or 0)
                    if not first_uncertain:
                        first_uncertain = time.time()
                        state['first_uncertain_ts'] = first_uncertain
                    if time.time() - first_uncertain < 180:
                        print(f'切房前复核：候选资格/执行未能确认（结果 {res}），先留在本房间继续观察，不盲目划走')
                        state['no_fudai_since'] = time.time()
                        state['next_switch_wait'] = app._rand_range('switch_room_after_no_fudai_min', [0.8, 1.2]) * 60
                        return False
                    print('切房前复核：候选连续 3 分钟仍无法完成或解析，为避免死锁允许切房')
                    state['first_uncertain_ts'] = 0
                    app.ignore_fudai_x(target['x'], 60, '复核连续未解析允许切房')
                    continue
                state['first_uncertain_ts'] = 0
            print('切房前复核完成：当前可见候选均明确不符合参与条件（或确无福袋），允许切房')
            return True
        finally:
            app._in_preswitch_check = False

    def try_switch_room(self, stats, state, current_hour, reason_text):
        """执行一次完整切房动作（复核 -> 上划 -> 房间状态重置）；返回是否已执行上划。"""
        app = self.app
        if not self.confirm_can_switch_before_swipe(stats, state, current_hour):
            return False
        max_sw = int(app._risk('max_room_switches_per_session', 0))
        limit_text = '不限' if max_sw <= 0 else str(max_sw)
        print(f"{reason_text}，切房前处理通过，上划切换直播间（本 session 第 {stats['swipe_times'] + 1} 次，上限 {limit_text}）")
        sw = _profile_val(app, 'room_switch_swipe', (540, 1400, 540, 700))
        app.swipe_room(sw[0], sw[1], sw[2], sw[3], 200)
        app.set_action('切换直播间：' + reason_text[:30])
        app.mark_room_changed()
        stats['swipe_times'] += 1
        app.bump_stat('room_switches')
        state['no_fudai_since'] = time.time()
        state['next_switch_wait'] = app._rand_range('switch_room_after_no_fudai_min', [0.8, 1.2]) * 60
        state['avatar_sig'] = None
        state['avatar_change_votes'] = 0
        state['first_uncertain_ts'] = 0
        app.operation.wait(6)
        try:
            checker = getattr(app, 'run_anchor_self_check', None)
            if callable(checker):
                checker()
        except Exception as exc:
            print('切房后锚点自检异常（忽略）：%r' % exc)
        return True
