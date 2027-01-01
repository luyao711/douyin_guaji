"""
抖音福袋挂机主控模块（测试版 douyin_guaji-test）。

模块划分：
  - panel_policy.py      : 纯规则解析与奖池准入策略（无 ADB/IO，毫秒级单测）
  - scheduler_policy.py  : 纯去留决策函数（同房配额/驻留/pending 铁律）
  - fudai_scheduler.py   : FudaiScheduler 类（候选评估、待开奖轮询、开奖结算、切房复核）
  - runtime_store.py     : 原子 JSON 持久化（DrawStateStore / UiStatePublisher）
  - config_store.py      : config.json（schema v2）读取/旧键兼容迁移/设备偏移持久化
  - device_ops.py        : ADB 设备与屏幕 OCR 原语（AdbDevice）
  - fudai_engine.py（本文件）: 设备守护、直播间判定与恢复、参与动作执行（评论/粉丝团/看播）、
                                面板打开与风控状态协调、run_loop 主循环编排。

所有点位/裁剪框以布局模块解析的 profile 为准：内置 1080x2160（MIX 2S）已验证预设，其他分辨率按锚点+dp 自动换算。
"""
import os
import random
import re
import sys
import time
import numpy as np
from PIL import Image
from datetime import datetime, timedelta
from device_ops import AdbDevice
from runtime_store import DrawStateStore, UiStatePublisher, atomic_write_json, same_fudai_identity, normalize_prize, room_key_matches, room_key_strong_match, room_key_core
from scheduler_policy import should_leave_room
import panel_policy
import config_store
from fudai_scheduler import FudaiScheduler
from ocr_worker import RestartableOCR, resolve_model_dirs
import json
import layout_profile
DEVICE_PROFILE = layout_profile.reference_profile()


def profile_value(obj, key):
    """读 DEVICE_PROFILE（或实例上注入的 profile 字典）里的键；测试里 __new__ 构造的对象没有 profile 时回退内置表。"""
    p = getattr(obj, 'profile', None)
    if isinstance(p, dict) and key in p:
        return p[key]
    return DEVICE_PROFILE[key]

RISK_DEFAULTS = {'enabled': True,
     'ocr_timeout_seconds': 25,
     'debug_dry_run': False,
     'reaction_delay_sec': [2, 8],
     'skip_rate': 0.1,
     'daily_join_limit': 20,
     'count_reset_hour': 0,
     'normal_fudai': True,
     'super_fudai': True,
     'tuangou_fudai': False,
     'min_remaining_sec': {'normal': 30, 'tuangou': 15, 'super': 30},
     'skip_conditions': ['开通店铺会员', '钻石', '绑定银行卡', '下单'],
     'click_jitter_px': 12,
     'swipe_duration_ms': [300, 700],
     'popup_close_delay_sec': [2, 6],
     'random_like_enabled': False,
     'random_like_interval_sec': [20, 60],
     'switch_room_after_no_fudai_min': [0.8, 1.2],
     'max_room_switches_per_session': 0,
     'night_sleep': {'enabled': True, 'start_hour': 1, 'end_hour': 7},
     'session_minutes': [120, 240],
     'rest_minutes': [30, 90],
     'monitor_wait_interval_sec': [10, 20],
     'draw_poll_before_sec': 25,
     'draw_poll_after_sec': 30,
     'screen_check_interval_sec': 60,
     'battery_check_interval_sec': 60,
     'forbidden_buttons': ['立即购买', '立即提现', '开心收下', '领取', '确认支付', '绑定银行卡', '开通会员'],
     'like_tap_point': (745, 1970),
     'session_rest_enabled': False,
     'max_countdown_sec': 3600,
     'fast_register_before_draw_sec': 150,
     'night_pending_grace_sec': 300,
     'fail_snapshot_min_interval_sec': 60,
     'device_retry_interval_sec': 30,
     'fanclub_daily_coin_limit': 20,
     'fanclub_host_cooldown_days': 7,
     'captcha_max_swipe_attempts': 1,
     'captcha_check_interval_sec': 8,
     'captcha_manual_max_wait_sec': 1800,
     'min_diamond_pool_total': 11,
     'allow_unknown_prize': True,
     'diamond_max_remaining_sec': 240,
     'physical_max_remaining_sec': 900,
     'unknown_max_remaining_sec': 300,
     'random_skip_ignore_sec': 30,
     'max_watch_task_minutes': 10,
     'watch_time_buffer_sec': 45,
     'watch_poll_interval_sec': 20,
     'max_joins_per_room': 2,
     'room_max_dwell_min': 15}

STRONG_FORBIDDEN_WORDS = ('立即购买', '立即提现', '确认支付', '开心收下', '绑定银行卡', '开通会员', '去支付', '立即下单', '马上抢', '领券购买', '抢券购买', '去购买', '立即领取', '确认下单', '去提现')

# 关键按钮 OCR 找框：关闭/确认类按钮可识别的文字（单字符关键词只做完全匹配，避免误命中普通正文）
CLOSE_BUTTON_KEYWORDS = ('×', '✕', '✖', 'x', 'X', '关闭', '我知道了', '知道了', '确定', '好的')
# 进入直播间后的锚点自检冷却（同一房间内至少间隔这么多秒才重新 OCR 自检）
ANCHOR_CHECK_COOLDOWN_SEC = 180

class DailyLogStream(object):
    """按自然日滚动的日志输出流：同时镜像到控制台，跨零点自动切文件，写失败不影响主流程。"""

    def __init__(self, data_dir, mirror=None):
        self.data_dir = data_dir
        self._mirror = mirror
        self._date = None
        self._fp = None
        self._open_today()

    def _open_today(self):
        today = datetime.now().strftime('%Y-%m-%d')
        if self._fp is not None and self._date == today:
            return
        try:
            if self._fp is not None:
                self._fp.close()
        except Exception:
            pass
        self._fp = None
        self._date = today
        try:
            self._fp = open(os.path.join(self.data_dir, today + '.log'), 'a', encoding='utf-8')
        except Exception:
            self._fp = None

    def write(self, obj):
        if self._mirror is not None:
            try:
                self._mirror.write(obj)
                self._mirror.flush()
            except Exception:
                pass
        self._open_today()
        if self._fp is not None:
            try:
                self._fp.write(obj)
            except Exception:
                pass
        return len(obj) if isinstance(obj, str) else 0

    def flush(self):
        for target in (self._mirror, self._fp):
            if target is not None:
                try:
                    target.flush()
                except Exception:
                    pass

    def isatty(self):
        return False

    def close(self):
        try:
            if self._fp is not None:
                self._fp.close()
        except Exception:
            pass
        self._fp = None

class FudaiEngine:
    """福袋抽奖相关操作类"""

    def __init__(self):
        self.device_id = 'xxxxxxxx'
        self.y_pianyi = 0
        self.resolution_ratio_x = 1080
        self.resolution_ratio_y = 2400
        self.base_dir = os.path.dirname(os.path.abspath(__file__))
        self.data_dir = os.path.abspath(os.environ.get('DOUYIN_TEST_DATA_DIR', self.base_dir))
        os.makedirs(self.data_dir, exist_ok=True)
        self._orig_stdout = sys.stdout
        self.log_stream = DailyLogStream(self.data_dir, mirror=sys.stdout)
        self.log_file = self.log_stream
        self.log_path = os.path.join(self.data_dir, datetime.now().strftime('%Y-%m-%d') + '.log')
        sys.stdout = self.log_stream
        self._fail_snapshot_last = {}
        self._fanclub_coin_spent_count = 0
        self._fanclub_draw_spent = 0
        self._last_live_avatar_sig = None
        self._in_preswitch_check = False
        self._manual_room_until = 0.0
        self._loop_fail_count = 0
        self.last_find_fudai_time = 0.0
        self.last_refresh_zhibo_list_time = 0.0
        self.super_fudai = False
        self.tuangou_fudai = False
        self.operation = AdbDevice(data_dir=self.data_dir)
        self.config_path = os.path.join(self.base_dir, 'config.json')
        self.runtime_state_path = os.path.join(self.data_dir, 'runtime_state.json')
        self.state_dir = self.data_dir
        self.draw_store = DrawStateStore(self.data_dir)
        self.ui_publisher = UiStatePublisher(self.data_dir)
        self.current_room = {'key': 'uninitialized', 'name': '未识别', 'confidence': 'none'}
        self._room_session_id = 'boot-' + str(os.getpid()) + '-' + str(int(time.time()))
        self._room_stats = {'enter_ts': time.time(), 'joins': 0}
        self._last_action_text = '正在启动初始化'
        self._last_ui_error = ''
        self._last_draw_observed_at = 0.0
        self._last_ui_status = 'starting'
        self._last_battery_check = 0.0
        self._unclosed_result = None
        self.test_mode = True
        self.target_keywords, self.skip_keywords, self.comment_pool = config_store.get_participation_lists(self.base_dir)
        self.calibration_offsets = config_store.get_device_offsets(self.base_dir)
        self.current_page_type = 1
        self.page_name = {1: '直播间页', 2: '关注的正在直播列表页', 3: '个人中心关注页', 4: '订单支付完成页', 5: '首页-个人中心', 6: '首页-内容推荐', 7: '下单页'}
        self.risk_config = self._load_risk_config()
        self.operation.set_safety_policy(test_mode=True)
        self.operation.click_jitter_px = int(self.risk_config.get('click_jitter_px', 12) or 0)
        self.operation.ocr = RestartableOCR(show_log=False, use_onnx=False, timeout=self._risk_pos('ocr_timeout_seconds', 25), **resolve_model_dirs(self.base_dir))
        self.fudai_ignore = {}
        self.last_active_candidates = []
        self.runtime_state = {}
        self.screen_metrics = {}
        self.layout_info = {}
        self._last_anchor_check = None
        self.profile = DEVICE_PROFILE
        self._cleanup_old_files()

    def apply_screen_metrics(self, metrics):
        """按屏幕参数（分辨率/密度/系统栏）解析本机布局；1080×2160 走已验证预设，其余按锚点+dp 换算。
        若 device_profiles.json 里有该机型（机型+分辨率+密度+导航+抖音版本）的 OCR 锚点校准档案，自动套用偏移。"""
        info = dict(metrics or {})
        profile = layout_profile.resolve_profile(info)
        calibration = None
        try:
            calibration = layout_profile.get_saved_calibration(getattr(self, 'base_dir', None) or '', info)
        except Exception as exc:
            print(f'读取设备校准档案异常（忽略）：{exc!r}')
        if calibration:
            layout_profile.apply_calibration(profile, calibration)
        self.screen_metrics = info
        self.profile = profile
        try:
            width, height = profile.get('resolution', (1080, 2160))
            self.resolution_ratio_x, self.resolution_ratio_y = int(width), int(height)
        except Exception:
            self.resolution_ratio_x, self.resolution_ratio_y = 1080, 2160
        self._anchor_check_ts = 0.0
        self._anchor_check_room = ''
        self._last_anchor_check = None
        self.layout_info = {
            'resolution': (self.resolution_ratio_x, self.resolution_ratio_y),
            'density': info.get('density'),
            'nav_mode': info.get('nav_mode'),
            'source': profile.get('layout_source', 'formula'),
            'model': profile.get('name'),
            'calibrated': bool(calibration),
            'anchor_offsets': dict(profile.get('anchor_offsets') or {'top_delta': 0, 'bottom_delta': 0}),
            'douyin_version': info.get('douyin_version'),
        }
        print('布局解析：' + layout_profile.describe_layout(info, profile))
        return profile

    def _maybe_anchor_self_check(self):
        """锚点自检入口：任何异常只打印不抛出，绝不阻塞主流程。"""
        try:
            return self.run_anchor_self_check()
        except Exception as exc:
            print(f'锚点自检异常（忽略，继续运行）：{exc!r}')
            return None

    def run_anchor_self_check(self, force=False, persist=True):
        """进入直播间后的 OCR 锚点自检与自动标定（device_profiles.json 机型档案）。

        在直播间画面里用两块宽松区域 OCR 找固定锚点文字：
          - 顶部主播信息区（主锚点）：“本场点赞 / 场点赞 / 人看过 / 官方认证”文字中心；
            品牌/活动直播间没有这行字时退回备用锚点：榜单行“带货总榜 / 人气榜 / 小时榜 / 直播广场”文字中心；
          - 底部输入栏：“说点什么 / 聊一聊 / 说两句”文字中心 → 底部锚点。
        与当前 profile 的期望位置比较：
          - 偏差在容差（5dp）内 → 判定布局正确（ok）；
          - 偏差在可校准范围（≤屏幕高度 12%）内 → 按增量平移对应锚点组并写入 device_profiles.json（calibrated）；
          - 偏差过大 → 判为误识别，拒绝校准（rejected）；
          - 找不到任何锚点或 OCR 异常 → 保持原布局（skipped / error），不影响运行。
        自检结果同时记录到 self._last_anchor_check 与 layout_info['anchor_check']，供桌面小窗展示。
        自检只调整布局坐标，不改变任何点击安全网关与业务规则。
        """
        now = time.time()
        room_key = str((getattr(self, 'current_room', None) or {}).get('key') or '')
        last_ts = float(getattr(self, '_anchor_check_ts', 0.0) or 0.0)
        last_room = str(getattr(self, '_anchor_check_room', '') or '')
        if not force and last_ts and now - last_ts < ANCHOR_CHECK_COOLDOWN_SEC and last_room == room_key:
            return {'status': 'skipped', 'top_delta': 0, 'bottom_delta': 0, 'anchors': {}, 'message': 'cooldown'}
        result = {'status': 'skipped', 'top_delta': 0, 'bottom_delta': 0, 'anchors': {}, 'message': ''}
        p = self.profile if isinstance(getattr(self, 'profile', None), dict) else DEVICE_PROFILE
        try:
            width, height = p.get('resolution', (1080, 2160))
            width, height = int(width), int(height)
        except Exception:
            width, height = 1080, 2160
        self._anchor_check_ts = now
        self._anchor_check_room = room_key

        def _finish(res):
            try:
                self._last_anchor_check = {
                    'status': res.get('status'),
                    'message': res.get('message') or '',
                    'top_delta': int(res.get('top_delta') or 0),
                    'bottom_delta': int(res.get('bottom_delta') or 0),
                    'ts': time.time(),
                    'anchors': res.get('anchors') or {},
                }
                if isinstance(getattr(self, 'layout_info', None), dict):
                    self.layout_info['anchor_check'] = {
                        'status': res.get('status'),
                        'message': res.get('message') or '',
                        'ts': self._last_anchor_check['ts'],
                    }
            except Exception:
                pass
            return res

        try:
            self.operation.capture_screen(self.device_id)
            top_boxes = self.find_ocr_text_boxes((0, max(0, int(height * 0.01)), width, max(2, int(height * 0.25))), 'anchor_top', 0)
            bottom_boxes = self.find_ocr_text_boxes((0, int(height * 0.78), max(2, int(width * 0.7)), height), 'anchor_bottom', 0)
        except Exception as exc:
            result['status'] = 'error'
            result['message'] = 'OCR异常：%r' % (exc,)
            print('锚点自检跳过（OCR异常，保持当前布局）：%r' % (exc,))
            return _finish(result)

        def _pick(boxes, keywords, kind='primary'):
            for b in boxes or []:
                if not isinstance(b, dict):
                    continue
                text = str(b.get('text') or '')
                if any(k in text for k in keywords):
                    try:
                        return b, float(b.get('cy')), kind
                    except (TypeError, ValueError):
                        continue
            return None, None, None

        top_hit, top_cy, top_kind = _pick(top_boxes, ('本场点', '场点赞', '人看过', '官方认证'), 'primary')
        if top_hit is None:
            top_hit, top_cy, top_kind = _pick(top_boxes, ('带货总榜', '人气榜', '小时榜', '直播广场'), 'alt')
        bot_hit, bot_cy, _ = _pick(bottom_boxes, ('说点什么', '聊一聊', '说两句'), 'primary')
        scale = layout_profile.profile_scale(p, getattr(self, 'screen_metrics', {}) or {})
        tol = max(8, int(round(5.0 * scale)))
        max_delta = max(40, int(round(height * 0.12)))
        anchors = {}
        deltas = {'top': 0, 'bottom': 0}
        top_expected_key = 'anchor_header_alt_y' if top_kind == 'alt' else 'anchor_header_y'
        for name, hit, cy, expected_key, kind in (('top', top_hit, top_cy, top_expected_key, top_kind),
                                                  ('bottom', bot_hit, bot_cy, 'anchor_input_bar_y', 'primary')):
            if hit is None:
                anchors[name] = {'found': False}
                continue
            try:
                expected = float(p.get(expected_key, DEVICE_PROFILE[expected_key]))
            except (TypeError, ValueError):
                expected = float(DEVICE_PROFILE[expected_key])
            delta = int(round(cy - expected))
            anchors[name] = {'found': True, 'text': str(hit.get('text') or ''), 'actual_y': int(round(cy)),
                             'expected_y': int(round(expected)), 'delta': delta, 'kind': kind}
            if abs(delta) > max_delta:
                result['status'] = 'rejected'
                result['anchors'] = anchors
                result['message'] = '锚点偏差过大（%s: %+d px，上限 %d px），拒绝校准' % (name, delta, max_delta)
                print('锚点自检拒绝校准：' + result['message'] + '，保持当前布局')
                return _finish(result)
            if abs(delta) > tol:
                deltas[name] = delta
        result['anchors'] = anchors
        if top_hit is None and bot_hit is None:
            result['status'] = 'skipped'
            result['message'] = '未识别到锚点文字'
            print('锚点自检：未在直播间画面识别到顶部/底部锚点文字，保持当前布局')
            return _finish(result)
        if deltas['top'] == 0 and deltas['bottom'] == 0:
            result['status'] = 'ok'
            result['message'] = '锚点位置与当前布局一致（容差 ±%d px）' % tol
            print('锚点自检通过：' + result['message'])
            return _finish(result)
        prev = p.get('anchor_offsets') if isinstance(p.get('anchor_offsets'), dict) else {}
        try:
            prev_top = int(prev.get('top_delta') or 0)
            prev_bottom = int(prev.get('bottom_delta') or 0)
        except (TypeError, ValueError):
            prev_top, prev_bottom = 0, 0
        total_top = prev_top + deltas['top']
        total_bottom = prev_bottom + deltas['bottom']
        if abs(total_top) > max_delta or abs(total_bottom) > max_delta:
            result['status'] = 'rejected'
            result['message'] = '累计偏移超出上限（上%+d/下%+d px），拒绝校准' % (total_top, total_bottom)
            print('锚点自检拒绝校准：' + result['message'] + '，保持当前布局')
            return _finish(result)
        layout_profile.apply_calibration(p, {'top_delta': deltas['top'], 'bottom_delta': deltas['bottom']})
        p['anchor_offsets'] = {'top_delta': total_top, 'bottom_delta': total_bottom}
        if isinstance(getattr(self, 'layout_info', None), dict):
            self.layout_info['calibrated'] = True
            self.layout_info['anchor_offsets'] = dict(p['anchor_offsets'])
        result['status'] = 'calibrated'
        result['top_delta'] = deltas['top']
        result['bottom_delta'] = deltas['bottom']
        result['message'] = '已按 OCR 锚点校准：顶部%+d px / 底部%+d px（累计 上%+d/下%+d）' % (
            deltas['top'], deltas['bottom'], total_top, total_bottom)
        print('锚点自检：' + result['message'])
        if persist:
            metrics = getattr(self, 'screen_metrics', {}) or {}
            saved = layout_profile.save_device_calibration(
                getattr(self, 'base_dir', None) or '', metrics, total_top, total_bottom,
                extra={'anchors': anchors})
            if saved:
                print('锚点校准结果已写入 %s（键：%s）' % (layout_profile.DEVICE_PROFILES_FILE, layout_profile.calibration_key(metrics)))
            else:
                print('锚点校准结果写盘失败（忽略，本次运行仍使用已校准布局）')
        res = _finish(result)
        try:
            if getattr(self, 'ui_publisher', None) is not None:
                self.publish_ui(force=True)
        except Exception:
            pass
        return res

    def layout_ui_summary(self):
        """生成给桌面小窗展示的设备/布局摘要（写入 ui_state.json 的 device_layout 字段）。"""
        info = getattr(self, 'layout_info', None) if isinstance(getattr(self, 'layout_info', None), dict) else {}
        metrics = getattr(self, 'screen_metrics', None) if isinstance(getattr(self, 'screen_metrics', None), dict) else {}
        profile = getattr(self, 'profile', None) if isinstance(getattr(self, 'profile', None), dict) else DEVICE_PROFILE
        res = info.get('resolution') or profile.get('resolution', (1080, 2160))
        try:
            resolution = [int(res[0]), int(res[1])]
        except (TypeError, ValueError, IndexError):
            resolution = [1080, 2160]
        offsets = profile.get('anchor_offsets') if isinstance(profile.get('anchor_offsets'), dict) else {}
        check = getattr(self, '_last_anchor_check', None) if isinstance(getattr(self, '_last_anchor_check', None), dict) else {}
        anchors = check.get('anchors') if isinstance(check.get('anchors'), dict) else {}

        def _anchor_side(side):
            side_info = anchors.get(side)
            if not isinstance(side_info, dict) or not side_info.get('found'):
                return {'found': False}
            try:
                return {
                    'found': True,
                    'text': str(side_info.get('text') or ''),
                    'actual_y': int(side_info.get('actual_y') or 0),
                    'expected_y': int(side_info.get('expected_y') or 0),
                    'delta': int(side_info.get('delta') or 0),
                    'kind': str(side_info.get('kind') or 'primary'),
                }
            except (TypeError, ValueError):
                return {'found': False}

        def _found(side):
            side_info = anchors.get(side)
            return bool(side_info.get('found')) if isinstance(side_info, dict) else False

        return {
            'model': profile.get('name') or metrics.get('model') or '',
            'resolution': resolution,
            'density': info.get('density', metrics.get('density')),
            'nav_mode': info.get('nav_mode', metrics.get('nav_mode')),
            'source': profile.get('layout_source', info.get('source', 'formula')),
            'calibrated': bool(profile.get('calibrated')),
            'top_delta': int(offsets.get('top_delta') or 0),
            'bottom_delta': int(offsets.get('bottom_delta') or 0),
            'douyin_version': metrics.get('douyin_version') or info.get('douyin_version') or profile.get('douyin_version') or '',
            'anchor_status': check.get('status') or '',
            'anchor_message': check.get('message') or '',
            'anchor_checked_ts': check.get('ts'),
            'anchor_top_found': _found('top'),
            'anchor_bottom_found': _found('bottom'),
            'anchors': {'top': _anchor_side('top'), 'bottom': _anchor_side('bottom')},
        }

    def _load_risk_config(self):
        cfg = json.loads(json.dumps(RISK_DEFAULTS))
        try:
            if os.path.exists(self.config_path):
                with open(self.config_path, 'r', encoding='utf-8') as f:
                    raw = json.load(f).get('risk_control', {}) or {}
                for k, v in raw.items():
                    if isinstance(v, dict) and isinstance(cfg.get(k), dict):
                        merged = dict(cfg[k])
                        merged.update(v)
                        cfg[k] = merged
                    else:
                        cfg[k] = v
            else:
                print('未找到 config.json，使用内置 risk_control 默认配置')
        except Exception as e:
            print(f'读取 risk_control 配置失败，使用默认值：{e}')
        return cfg

    def _cleanup_old_files(self):
        """日志/截图/现场保留最近 7 天：logs、pic 时间戳截图、participation_shots、award_shots、_probe/fail"""
        try:
            now = time.time()
            keep_seconds = 7 * 86400
            for name in os.listdir(self.state_dir):
                full = os.path.join(self.state_dir, name)
                if re.match('^\\d{4}-\\d{2}-\\d{2}\\.log$', name) and os.path.isfile(full):
                    if now - os.path.getmtime(full) > keep_seconds:
                        os.remove(full)
            pic_dir = os.path.join(self.state_dir, 'pic')
            if os.path.isdir(pic_dir):
                for name in os.listdir(pic_dir):
                    if re.match('^\\d{4}-\\d{2}-\\d{2}-\\d{2}-\\d{2}-\\d{2}\\.png$', name):
                        full = os.path.join(pic_dir, name)
                        if os.path.isfile(full) and now - os.path.getmtime(full) > keep_seconds:
                            os.remove(full)
            for sub in ('participation_shots', 'award_shots', os.path.join('_probe', 'fail')):
                folder = os.path.join(self.state_dir, sub)
                if not os.path.isdir(folder):
                    continue
                for name in os.listdir(folder):
                    full = os.path.join(folder, name)
                    try:
                        if os.path.isfile(full) and now - os.path.getmtime(full) > keep_seconds:
                            os.remove(full)
                    except Exception:
                        pass
        except Exception as e:
            print(f'清理旧日志/截图失败（忽略）：{e}')

    def _today_str(self):
        try:
            reset_hour = int(self.risk_config.get('count_reset_hour', 0) or 0)
        except Exception:
            reset_hour = 0
        return (datetime.now() - timedelta(hours=reset_hour)).strftime('%Y-%m-%d')

    def _ensure_state_today(self):
        if not isinstance(self.runtime_state, dict) or not self.runtime_state:
            self.load_runtime_state()
            return
        today = self._today_str()
        if self.runtime_state.get('date') != today:
            print(f"运行中跨天（{self.runtime_state.get('date')} -> {today}），每日参与计数清零")
            self.runtime_state['date'] = today
            self.runtime_state['daily_join_count'] = 0
            self.runtime_state['fanclub_coin_spent'] = 0
            self.save_runtime_state()

    def load_runtime_state(self):
        default = {'date': self._today_str(), 'daily_join_count': 0, 'fanclub_coin_spent': 0, 'fanclub_coin_spent_total': 0, 'fanclub_host_spend': {}, 'stats': {'detected': 0, 'joined': 0, 'wins': 0, 'no_award': 0, 'skipped_random': 0, 'skipped_limit': 0, 'skipped_time': 0, 'skipped_tuangou': 0, 'skipped_type': 0, 'skipped_content': 0, 'skipped_condition': 0, 'join_failed': 0, 'room_switches': 0, 'errors_recovered': 0, 'draw_timeouts': 0, 'popups_dismissed': 0, 'suspected_join': 0, 'session_rests': 0, 'device_lost': 0}, 'last_update': datetime.now().strftime('%Y-%m-%d %H:%M:%S')}
        state = None
        try:
            if os.path.exists(self.runtime_state_path):
                with open(self.runtime_state_path, 'r', encoding='utf-8') as f:
                    state = json.load(f)
        except Exception as e:
            print(f'读取 runtime_state.json 失败，重建：{e}')
        if not isinstance(state, dict):
            state = default
        today = self._today_str()
        if state.get('date') != today:
            print(f"日期变更（{state.get('date')} -> {today}），每日参与计数清零")
            host_spend = state.get('fanclub_host_spend', {}) if isinstance(state.get('fanclub_host_spend'), dict) else {}
            state = default
            state['fanclub_host_spend'] = host_spend
        else:
            merged_stats = dict(default['stats'])
            merged_stats.update(state.get('stats', {}) or {})
            state['stats'] = merged_stats
            state.setdefault('daily_join_count', 0)
            state.setdefault('fanclub_coin_spent', 0)
            state.setdefault('fanclub_coin_spent_total', 0)
            state.setdefault('fanclub_host_spend', {})
        self.runtime_state = state
        self.save_runtime_state()
        return self.runtime_state

    def save_runtime_state(self):
        try:
            self.runtime_state['last_update'] = datetime.now().strftime('%Y-%m-%d %H:%M:%S')
            atomic_write_json(self.runtime_state_path, self.runtime_state)
        except Exception as e:
            print(f'保存 runtime_state.json 失败：{e}')

    def bump_stat(self, key, n=1):
        if not self.runtime_state:
            self.load_runtime_state()
        stats = self.runtime_state.setdefault('stats', {})
        stats[key] = int(stats.get(key, 0)) + n
        self.save_runtime_state()

    def can_join_today(self):
        self._ensure_state_today()
        limit = self._risk_int('daily_join_limit', 20)
        if limit <= 0:
            return True
        return int(self.runtime_state.get('daily_join_count', 0)) < limit

    def inc_daily_join(self):
        self._ensure_state_today()
        self.runtime_state['date'] = self._today_str()
        self.runtime_state['daily_join_count'] = int(self.runtime_state.get('daily_join_count', 0)) + 1
        self.save_runtime_state()
        print(f"今日已参与福袋次数：{self.runtime_state['daily_join_count']}/{self.risk_config.get('daily_join_limit', 20)}")

    def _risk_int(self, key, default):
        try:
            cfg = getattr(self, 'risk_config', None) or {}
            return int(cfg.get(key, default))
        except Exception:
            return int(default)

    def _risk_pos(self, key, default):
        """正数配置：缺失/None/≤0 一律回退默认值（用于 0 会导致死循环或异常行为的间隔/超时，不再用 `or 默认`）。
        其余“0 有明确语义（关闭/不限）”的键请直接用 _risk()/float()/_risk_int()，它们会尊重显式 0。"""
        try:
            val = float(self._risk(key, default))
        except (TypeError, ValueError):
            return float(default)
        return val if val > 0 else float(default)

    def fanclub_coin_budget_left(self):
        """今日剩余可花钻次数（持久化在 runtime_state，重启不重置）。"""
        try:
            if isinstance(getattr(self, 'runtime_state', None), dict) and self.runtime_state:
                self._ensure_state_today()
                used = int(self.runtime_state.get('fanclub_coin_spent', 0) or 0)
            else:
                used = 0
            limit = self._risk_int('fanclub_daily_coin_limit', 20)
            return max(0, limit - used)
        except Exception:
            return 0

    def inc_fanclub_coin_spent(self):
        try:
            self._ensure_state_today()
            self.runtime_state['fanclub_coin_spent'] = int(self.runtime_state.get('fanclub_coin_spent', 0) or 0) + 1
            self.runtime_state['fanclub_coin_spent_total'] = int(self.runtime_state.get('fanclub_coin_spent_total', 0) or 0) + 1
            host_key = room_key_core((getattr(self, 'current_room', None) or {}).get('key'))
            if host_key:
                hs = self.runtime_state.setdefault('fanclub_host_spend', {})
                now_ts = time.time()
                hs[host_key] = now_ts
                for k in list(hs.keys()):
                    if now_ts - float(hs.get(k, 0) or 0) > 60 * 86400:
                        hs.pop(k, None)
            self.save_runtime_state()
        except Exception as exc:
            print(f'记录粉丝团花费失败（忽略）：{exc!r}')

    def fanclub_host_cooldown_left(self):
        """当前主播距离上次花 1 钻冷却还剩多少秒（0 表示可以花）；session 未识别主播键不限制。"""
        days = float(self._risk('fanclub_host_cooldown_days', 7) or 0)
        if days <= 0:
            return 0
        host_key = room_key_core((getattr(self, 'current_room', None) or {}).get('key'))
        if not host_key:
            return 0
        rt = getattr(self, 'runtime_state', None)
        if not isinstance(rt, dict):
            return 0
        last_ts = float((rt.get('fanclub_host_spend') or {}).get(host_key, 0) or 0)
        if not last_ts:
            return 0
        return max(0, int(last_ts + days * 86400 - time.time()))

    def set_action(self, text):
        try:
            self._last_action_text = str(text or '')[:120]
        except Exception:
            pass

    def publish_ui(self, run_status=None, force=False):
        if not self.runtime_state:
            self.load_runtime_state()
        if run_status:
            self._last_ui_status = run_status
        ocr_error = getattr(self.operation.ocr, 'last_error', '') if getattr(self.operation, 'ocr', None) else ''
        self._last_ui_error = ocr_error or self._last_ui_error
        try:
            self.ui_publisher.publish(self.draw_store, running=self._last_ui_status != 'stopped', run_status=self._last_ui_status, current_room=self.current_room, daily_joined=int(self.runtime_state.get('daily_join_count', 0)), daily_limit=self._risk_int('daily_join_limit', 20), test_mode=True, last_error=self._last_ui_error, force=force, fanclub_spent=int(self.runtime_state.get('fanclub_coin_spent', 0) or 0), fanclub_limit=self._risk_int('fanclub_daily_coin_limit', 20), last_action=getattr(self, '_last_action_text', '') or '', today_stats={k: int((self.runtime_state.get('stats') or {}).get(k, 0) or 0) for k in ('skipped_content', 'skipped_tuangou', 'skipped_time', 'skipped_random', 'skipped_condition')}, device_layout=self.layout_ui_summary())
        except Exception as exc:
            print('发布桌面状态失败（不影响安全停止）：%r' % exc)

    def close(self):
        self.publish_ui(run_status='stopped', force=True)
        try:
            if getattr(self.operation, 'ocr', None):
                self.operation.ocr.close()
        except Exception:
            pass
        try:
            if getattr(self, 'log_stream', None):
                self.log_stream.close()
        except Exception:
            pass
        try:
            if getattr(self, '_orig_stdout', None) is not None:
                sys.stdout = self._orig_stdout
        except Exception:
            pass

    def refresh_room_identity(self):
        """从顶部主播区域提取房间名；失败时使用本次会话标识，重启后不与未知房间误匹配。"""
        candidates = []
        try:
            p = self.profile if isinstance(getattr(self, 'profile', None), dict) else DEVICE_PROFILE
            rx1, ry1, rx2, ry2 = p['room_identity_crop']
            src = os.path.join(self.data_dir, 'pic', 'screenshot.png')
            with Image.open(src) as source:
                img = source.convert('L').crop((rx1, ry1, min(rx2, source.width), ry2))
            result = self.operation.ocr.ocr(np.array(img))
            candidates = []
            for item in result[0] if result and result[0] else []:
                text = str(item[1][0]).strip()
                if not text or any((k in text for k in ('关注', '直播广场', '小时榜', '人气', '看过', '服务保障', '旗舰店：', '本场点', '带货总榜'))):
                    continue
                if not re.search('[\\u4e00-\\u9fffA-Za-z]', text) or len(text) < 2:
                    continue
                top = min((p[1] for p in item[0]))
                left = min((p[0] for p in item[0]))
                if left < p['room_identity_max_left']:
                    candidates.append((top, left, text))
            if candidates:
                candidates.sort()
                name = re.sub('[\\s.…·]+$', '', candidates[0][2])[:40]
                self.current_room = {'key': 'name:' + normalize_prize(name), 'name': name, 'confidence': 'ocr'}
        except Exception as exc:
            print('直播间身份识别失败，使用会话标识：%r' % exc)
            candidates = []
        if not candidates:
            if str(self.current_room.get('key') or '').startswith('name:'):
                self.current_room = dict(self.current_room, confidence='stale')
            else:
                self.current_room = {'key': 'session:' + self._room_session_id, 'name': '未识别', 'confidence': 'session'}
        return dict(self.current_room)

    def mark_room_changed(self):
        self._room_stats = {'enter_ts': time.time(), 'joins': 0}
        self._room_session_id = 'room-' + str(os.getpid()) + '-' + str(int(time.time() * 1000))
        self.current_room = {'key': 'session:' + self._room_session_id, 'name': '未识别', 'confidence': 'session'}
        if hasattr(self, 'fudai_ignore') and self.fudai_ignore is not None:
            self.fudai_ignore.clear()
            if hasattr(self, 'fudai_ignore_pos') and self.fudai_ignore_pos:
                self.fudai_ignore_pos.clear()

    def capture_avatar_signature(self):
        try:
            p = self.profile if isinstance(getattr(self, 'profile', None), dict) else DEVICE_PROFILE
            src = os.path.join(self.data_dir, 'pic', 'screenshot.png')
            with Image.open(src) as im:
                return np.asarray(im.convert('L').crop(tuple(p['avatar_crop'])).resize(tuple(p['avatar_sig_size'])), dtype=np.float32)
        except Exception:
            return None

    def detect_external_room_change(self, state):
        """连续两次头像区域明显变化才认定手动/外部换房，防止礼物贴纸遮挡造成误判。"""
        now = time.time()
        sig = self.capture_avatar_signature()
        if sig is None:
            return False
        base = state.get('avatar_sig')
        if base is None:
            state['avatar_sig'] = sig
            state['avatar_change_votes'] = 0
            return False
        diff = float(np.mean(np.abs(sig - base)))
        if diff > 25.0:
            state['avatar_change_votes'] = int(state.get('avatar_change_votes', 0)) + 1
        else:
            state['avatar_change_votes'] = 0
            state['avatar_sig'] = 0.2 * sig + 0.8 * base
        if state['avatar_change_votes'] < 2:
            return False
        self.mark_room_changed()
        state['avatar_sig'] = sig
        state['avatar_change_votes'] = 0
        state['no_fudai_since'] = now
        state['next_switch_wait'] = self._rand_range('switch_room_after_no_fudai_min', [0.8, 1.2]) * 60
        state['first_uncertain_ts'] = 0
        self._manual_room_until = now + 180
        self.publish_ui(force=True)
        print('检测到连续头像变化（diff=%.1f，疑似手动切换直播间）：已清零无福袋计时、清空旧房间槽位忽略，3分钟内禁用随机跳过' % diff)
        return True

    def classify_room_match(self, record):
        """三态房间判定：'match' 同房间 / 'uncertain' 无法确认（OCR 失败、遮罩变暗）/ 'mismatch' 明确换房。

        开奖弹窗与抽奖动画自带全屏遮罩，会让顶部主播名 OCR 失败、头像变暗；
        旧逻辑把这种情况当成“换了房间”，导致整段开奖窗口空转（12-27 的 3 条 unknown 即此原因）。
        名称只有“弱包含”时（如矩阵号「示例甄选」vs「示例甄选美丽生活」，也可能是 OCR 截断）不再仅凭名字直接判 match，
        继续走头像签名二次确认；强名称匹配（完全相等/短名>=长名*0.8/公共前缀>=4 且>=0.6）仍直接判同房。
        """
        if not record:
            return 'mismatch'
        cur_key = str(self.current_room.get('key') or '')
        rec_key = str(record.get('room_key') or '')
        if room_key_strong_match(rec_key, cur_key):
            return 'match'
        name_weak = room_key_matches(rec_key, cur_key)
        cur_sig = self.capture_avatar_signature()
        rec_sig = record.get('avatar_sig')
        diff = None
        corr = None
        if rec_sig is not None and cur_sig is not None:
            try:
                rec_arr = np.asarray(rec_sig, dtype=np.float32)
                diff = float(np.mean(np.abs(cur_sig - rec_arr)))
                if float(cur_sig.std()) > 0.001 and float(rec_arr.std()) > 0.001:
                    a = (cur_sig - float(cur_sig.mean())) / (float(cur_sig.std()) + 0.001)
                    b = (rec_arr - float(rec_arr.mean())) / (float(rec_arr.std()) + 0.001)
                    corr = float(np.mean(a * b))
            except Exception:
                diff, corr = (None, None)
        if diff is not None:
            if diff < 22.0:
                return 'match'
            if corr is not None and corr > 0.8 and (diff < 90.0):
                return 'uncertain'
            if diff < 45.0:
                return 'uncertain'
            return 'mismatch'
        if name_weak:
            return 'uncertain'
        if cur_key.startswith('session:') or not cur_key:
            return 'uncertain'
        if rec_key.startswith('session:') or not rec_key:
            return 'uncertain'
        return 'mismatch'

    def room_matches(self, record):
        """保留布尔接口：明确换房才返回 False；无法确认时按“仍可能是原房间”处理。"""
        return self.classify_room_match(record) != 'mismatch'

    def restore_pending_draws(self):
        now = time.time()
        for item in list(self.draw_store.pending):
            if float(item.get('draw_ts') or 0) < now - 120:
                print('恢复时发现已错过开奖，标记结果未确认：%s' % (item.get('prize') or item.get('prize_raw') or ''))
                self.draw_store.complete(item.get('draw_id'), 'unknown', '程序重启/停跑时已错过开奖', '', now)
        for item in self.draw_store.pending:
            cleaned_p = self.display_prize(item.get('prize') or item.get('prize_raw'), item.get('type'))
            if cleaned_p and cleaned_p != item.get('prize'):
                item['prize'] = cleaned_p
        self.draw_store.save()
        deduped = []
        for item in self.draw_store.pending:
            if any((same_fudai_identity(x, item, time_tolerance=30) for x in deduped)):
                print('恢复时发现重复待开奖记录，已合并去重：%s | %s' % (item.get('room_name'), item.get('prize')))
                continue
            deduped.append(item)
        if len(deduped) != len(self.draw_store.pending):
            self.draw_store.pending = deduped
            self.draw_store.save()
        print('已从电脑恢复待开奖 %d 个' % len(self.draw_store.pending))
        return self.draw_store.pending

    def register_pending(self, record):
        record = dict(record)
        record.setdefault('room_key', self.current_room.get('key'))
        record.setdefault('room_name', self.current_room.get('name'))
        record.setdefault('created_at', time.time())
        if not record.get('avatar_sig'):
            sig = self.capture_avatar_signature()
            if sig is not None:
                record['avatar_sig'] = sig.tolist()
        saved = self.draw_store.add_or_update(record)
        self.set_action('已参与「%s」，等待开奖' % (saved.get('prize') or '')[:20])
        print('已持久化待开奖：%s | %s | %s' % (saved.get('room_name'), saved.get('prize'), saved.get('draw_id', '')[:8]))
        self.publish_ui(force=True)
        return saved

    def complete_pending(self, record, result_status, evidence='', screenshot='', observed_at=None):
        draw_id = record.get('draw_id') if isinstance(record, dict) else None
        if draw_id:
            completed = self.draw_store.complete(draw_id, result_status, evidence, screenshot, observed_at)
        else:
            completed = self.draw_store.complete_matching(record, result_status, evidence, screenshot, observed_at)
        if completed:
            if result_status in ('win', 'tuangou_win'):
                self.bump_stat('wins')
            elif result_status == 'no_award':
                self.bump_stat('no_award')
            elif result_status == 'unknown':
                self.bump_stat('draw_timeouts')
            print('开奖结果已记录：%s -> %s' % (completed.get('prize'), result_status))
        self.publish_ui(force=True)
        return completed

    def display_prize(self, raw_text, ftype):
        return panel_policy.display_prize(raw_text, ftype)

    def calibrate_pending_draw(self, record, candidates, shot_ts, tolerance=25):
        """用同房间左上角图标的最新倒计时校准待开奖时间；差异过大拒绝校准防串轮次。"""
        if not record or not isinstance(shot_ts, (int, float)):
            return False
        try:
            old_ts = float(record.get('draw_ts') or 0)
        except (TypeError, ValueError):
            return False
        if not old_ts:
            return False
        slot = record.get('slot')
        choices = [c for c in candidates or [] if c.get('kind') == 'countdown' and c.get('seconds') is not None]
        if not choices:
            return False
        same_slot = [c for c in choices if c.get('slot') == slot]
        best = None
        best_diff_abs = None
        best_diff = 0.0
        for c in same_slot or choices:
            diff = float(shot_ts) + int(c['seconds']) - old_ts
            if abs(diff) <= tolerance and (best_diff_abs is None or abs(diff) < best_diff_abs):
                best, best_diff_abs, best_diff = (c, abs(diff), diff)
        if best is None:
            return False
        record['last_icon_check_ts'] = float(shot_ts)
        record['last_icon_seconds'] = int(best['seconds'])
        if best_diff_abs >= 1.5:
            new_ts = float(shot_ts) + int(best['seconds'])
            record['draw_ts'] = new_ts
            record['last_calibrated_ts'] = float(shot_ts)
            print('按左上角图标倒计时校准开奖时间：%s（修正 %+.1f 秒）' % (datetime.fromtimestamp(new_ts).strftime('%H:%M:%S'), best_diff))
        self.draw_store.save()
        self.publish_ui(force=True)
        return True

    def save_action_screenshot(self):
        try:
            src = os.path.join(self.data_dir, 'pic', 'screenshot.png')
            folder = os.path.join(self.data_dir, 'participation_shots')
            os.makedirs(folder, exist_ok=True)
            dst = os.path.join(folder, datetime.now().strftime('%Y%m%d-%H%M%S-%f') + '.png')
            import shutil
            shutil.copyfile(src, dst)
            return dst
        except Exception:
            return ''

    def save_result_screenshot(self, draw_id='result'):
        """只复制电脑当前截图；手机端不落业务截图。"""
        try:
            src = os.path.join(self.data_dir, 'pic', 'screenshot.png')
            if not os.path.isfile(src):
                return ''
            folder = os.path.join(self.data_dir, 'award_shots')
            os.makedirs(folder, exist_ok=True)
            dst = os.path.join(folder, '%s-%s.png' % (datetime.now().strftime('%Y%m%d-%H%M%S'), str(draw_id)[:12]))
            import shutil
            shutil.copyfile(src, dst)
            return dst
        except Exception as exc:
            print('保存结果截图失败：%r' % exc)
            return ''

    def _risk(self, key, default=None):
        val = (getattr(self, 'risk_config', None) or {}).get(key, default)
        return default if val is None else val

    def _rand_range(self, key, default):
        val = self.risk_config.get(key, default)
        try:
            lo, hi = (float(val[0]), float(val[1]))
        except Exception:
            lo, hi = (float(default[0]), float(default[1]))
        if lo > hi:
            lo, hi = (hi, lo)
        return random.uniform(lo, hi)

    def _popup_delay(self):
        if not self.risk_config.get('enabled', True):
            return
        lo, hi = self._risk('popup_close_delay_sec', [2, 6])
        sec = self._rand_range('popup_close_delay_sec', [2, 6])
        print(f'弹窗点击前随机等待 {sec:.1f} 秒')
        time.sleep(sec)

    def save_fail_snapshot(self, reason):
        """保存失败现场：截图 + 当前日志关键上下文（写在 data_dir/_probe/fail，同一原因限流）"""
        try:
            now = time.time()
            interval = float(self._risk('fail_snapshot_min_interval_sec', 60))
            last = getattr(self, '_fail_snapshot_last', None)
            if last is None:
                last = self._fail_snapshot_last = {}
            if now - float(last.get(reason, 0) or 0) < interval:
                return
            last[reason] = now
            fail_dir = os.path.join(self.state_dir, '_probe', 'fail')
            os.makedirs(fail_dir, exist_ok=True)
            stamp = datetime.now().strftime('%Y%m%d-%H%M%S')
            src = os.path.join(self.state_dir, 'pic', 'screenshot.png')
            if os.path.exists(src):
                import shutil
                shutil.copyfile(src, os.path.join(fail_dir, f'{stamp}-{reason}.png'))
            with open(os.path.join(fail_dir, f'{stamp}-{reason}.txt'), 'w', encoding='utf-8') as f:
                f.write(f"time={datetime.now().strftime('%Y-%m-%d %H:%M:%S')}\nreason={reason}\n")
            print(f'已保存失败现场：{fail_dir}/{stamp}-{reason}.png/.txt')
        except Exception as e:
            print(f'保存失败现场异常（忽略）：{e}')

    def _forbidden_words(self):
        words = []
        for w in list(self.risk_config.get('forbidden_buttons', []) or []) + list(STRONG_FORBIDDEN_WORDS):
            if w and w not in words:
                words.append(w)
        return words

    def safe_click_point(self, x, y, action='general', half_w=70, half_h=36, context=''):
        """安全点击网关：点击前对整宽弹窗区域做一次 OCR，按“文字框坐标”判断落点是否压在禁点词
        （立即购买/提现/领取等）文字框上（外扩 pad=24px），命中则拒绝点击。
        测试模式的“绝不点主按钮”因此从约定变成机制；同一弹窗里带禁词的正文不会拦住对 X / 我知道了 的点击。
        整窗读空时用二值化再补扫一次；校验做不了（OCR 异常/裁剪失败）同样拒绝点击（fail-closed）。
        注：half_w / half_h 参数为兼容旧调用保留，已不再使用（扫描区域由 profile 的 safe_click_scan_crop 决定）。"""
        try:
            scan_x1, scan_y1, scan_x2, scan_y2 = profile_value(self, 'safe_click_scan_crop')
            boxes = self.find_ocr_text_boxes((scan_x1, scan_y1, scan_x2, scan_y2), 'safe_click_scan', 0)
            if not boxes:
                boxes = self.find_ocr_text_boxes((scan_x1, scan_y1, scan_x2, scan_y2), 'safe_click_scan', 1)
            hit = panel_policy.forbidden_word_hit_at_point(boxes, x, y, self._forbidden_words(), pad=24)
            if hit:
                word, box = hit
                print(f'安全点击拦截：{context or action} 落点({int(x)},{int(y)}) 压在禁点词“{word}”文字框（{box.get("text", "")!r}）上，拒绝点击')
                self.save_fail_snapshot('safe_click_blocked')
                return False
        except Exception as exc:
            print(f'安全点击校验异常，按安全策略拒绝点击（{context or action}）：{exc!r}')
            self.save_fail_snapshot('safe_click_error')
            return False
        ok = self.operation.tap(self.device_id, int(x), int(y), action=action)
        if ok is False:
            print(f'安全点击已通过校验，但 adb 点击未成功（超时或返回非0）：{context or action} 落点({int(x)},{int(y)})')
            return False
        return True

    def slot_from_x(self, x):
        """把图标中心 x 换算成 4 个槽位之一（按 1080 宽度基准归一化，兼容任意分辨率）。"""
        try:
            prof = getattr(self, 'profile', None)
            width = int(prof.get('resolution', (1080, 2160))[0]) if isinstance(prof, dict) else 1080
            ref_x = float(x) * 1080.0 / max(1, width)
            return max(0, min(3, int(round((ref_x - 45.0) / 126.0))))
        except Exception:
            return 0

    def ignore_fudai_x(self, x, seconds, reason=''):
        slot = self.slot_from_x(x)
        self.ignore_fudai_slot(slot, seconds, reason, x=x)

    def ignore_fudai_slot(self, slot, seconds, reason='', x=None):
        try:
            wait = max(5, int(seconds)) + 8
        except Exception:
            wait = 60
        self.fudai_ignore[int(slot)] = time.time() + wait
        if not hasattr(self, 'fudai_ignore_pos'):
            self.fudai_ignore_pos = {}
        if x is not None:
            self.fudai_ignore_pos[int(slot)] = float(x)
        print(f'忽略第{int(slot) + 1}槽位福袋约 {wait} 秒（{reason}）')

    def is_candidate_ignored(self, cand):
        """位置感知忽略：图标左右滑动换位后，新滑入该槽位的图标不继承原位置忽略。"""
        if not cand:
            return False
        now = time.time()
        pos_map = getattr(self, 'fudai_ignore_pos', {}) or {}
        cx = cand.get('tap_x', cand.get('x'))
        slot = cand.get('slot')
        for s, exp in list(self.fudai_ignore.items()):
            if exp <= now:
                continue
            ox = pos_map.get(s)
            if cx is not None and ox is not None:
                if abs(float(cx) - float(ox)) < 55:
                    return True
            elif s == slot:
                return True
        return False

    def purge_fudai_ignore(self):
        now = time.time()
        pos_map = getattr(self, 'fudai_ignore_pos', None)
        for slot in list(self.fudai_ignore.keys()):
            if self.fudai_ignore[slot] <= now:
                del self.fudai_ignore[slot]
                if pos_map is not None and slot in pos_map:
                    del pos_map[slot]

    def get_candidate_meta(self, x):
        slot = self.slot_from_x(x)
        for c in self.last_active_candidates:
            if c.get('slot') == slot:
                return c
        return {}

    def close_panel_outside(self):
        """点面板外关闭当前福袋详情（安全区域，不点击任何按钮文案）"""
        px, py = profile_value(self, 'panel_outside_close_point')
        self.safe_click_point(px, py, action='close_panel', half_w=60, half_h=30, context='close_panel_outside')
        self.operation.wait(1.5)

    def compare_captcha_tiles(self):
        """在滑块验证码截图里定位拼图缺口：先找高亮块左缘，再沿同一行找深色缺口，返回水平距离（像素）。"""
        rv_box = profile_value(self, 'robot_verification_crop')
        self.operation.crop_region(tuple(rv_box[:2]), tuple(rv_box[2:]), '', 'robot_verification')
        pic_path = os.path.join(self.data_dir, 'pic', 'robot_verification.png')
        with Image.open(pic_path) as raw:
            rgb = raw.convert('RGB')
        arr = np.asarray(rgb, dtype=np.int16)
        height, width = arr.shape[0], arr.shape[1]
        top_pad, bottom_pad, left_pad, right_pad = 20, 30, 5, 40
        bright = (arr[..., 0] > 240) & (arr[..., 1] > 240) & (arr[..., 2] > 240)
        dark = (arr[..., 0] < 50) & (arr[..., 1] < 55) & (arr[..., 2] < 85) & (arr.sum(axis=2) < 150)
        start_x = start_y = None
        for y in range(top_pad, height - bottom_pad):
            hits = np.nonzero(bright[y, left_pad:width - right_pad])[0]
            if hits.size:
                start_x, start_y = int(hits[0]) + left_pad, y
                print(start_x, start_y)
                break
        if start_x is None:
            return None
        offsets = np.nonzero(dark[start_y, start_x:width - right_pad])[0]
        if not offsets.size:
            return None
        gap_x = start_x + int(offsets[0])
        print(gap_x, start_y)
        distance = gap_x - start_x
        print('需要滑动的距离为{}'.format(distance))
        return distance

    def _parse_countdown_text(self, text):
        return panel_policy.parse_countdown_text(text)

    def _bag_icon_tap_y(self, label_cy, p=None, strip_y1=None, strip_y2=None):
        """福袋图标点击 y：由标签文字框中心向上偏移 icon_label_tap_dy 得到（图标在标签正上方）；
        偏移后超出图标标签区或异常时回退 profile 的 icon_tap_y。"""
        prof = p if isinstance(p, dict) else (self.profile if isinstance(getattr(self, 'profile', None), dict) else DEVICE_PROFILE)
        try:
            fallback = int(prof.get('icon_tap_y', DEVICE_PROFILE['icon_tap_y']))
        except (TypeError, ValueError):
            fallback = int(DEVICE_PROFILE['icon_tap_y'])
        try:
            dy = int(prof.get('icon_label_tap_dy', DEVICE_PROFILE['icon_label_tap_dy']))
            strip = prof.get('icon_label_strip_crop') or DEVICE_PROFILE['icon_label_strip_crop']
            top = int(strip_y1) if strip_y1 is not None else int(strip[1])
            bottom = int(strip_y2) if strip_y2 is not None else int(strip[3])
            tap_y = int(round(float(label_cy))) + dy
            if tap_y < top or tap_y >= bottom:
                return fallback
            return tap_y
        except (TypeError, ValueError):
            return fallback

    def _get_fudai_candidates_by_ocr(self):
        """按图标标签真实中心位置返回候选（点击点 tap_x 取标签中心 x，tap_y 由标签框几何向上偏移得到图标中心，
        偏移越界/异常时回退 profile 的 icon_tap_y；不按槽位死坐标）。"""
        p = self.profile if isinstance(getattr(self, 'profile', None), dict) else DEVICE_PROFILE
        screen_w = int(p.get('resolution', (1080, 2160))[0])
        dup_gap = max(24, 45 * screen_w // 1080)
        try:
            x1, y1, x2, y2 = p['icon_label_strip_crop']
            self.operation.crop_region((x1, y1), (x2, y2), '', 'fudai_icon_strip')
            path = self.data_dir + '/pic/fudai_icon_strip.png'
            base_img = Image.open(path).convert('L')
            found = []
            for mode in (0, 2):
                img = base_img if mode == 0 else base_img.point(lambda v: 0 if v < 180 else 255)
                result = self.operation.ocr.ocr(np.array(img))
                if not result or not result[0]:
                    continue
                for item in result[0]:
                    if not item or len(item) < 2:
                        continue
                    text = item[1][0] if item[1] else ''
                    box = item[0]
                    if not text or not box or '已领取' in text:
                        continue
                    rel_cx = sum((pt[0] for pt in box)) / 4.0
                    rel_cy = sum((pt[1] for pt in box)) / 4.0
                    abs_cx = x1 + rel_cx
                    abs_cy = y1 + rel_cy
                    if abs_cy < p['icon_label_min_cy']:
                        continue
                    kind = None
                    prio = 0
                    secs = None
                    if '已参与' in text:
                        kind, prio = ('participated', 1)
                    elif '待参与' in text:
                        kind, prio = ('pending', 1)
                    else:
                        secs = self._parse_countdown_text(text)
                        if secs is not None:
                            kind, prio = ('countdown', 0)
                    if not kind:
                        continue
                    tap_x = int(round(abs_cx))
                    if any((abs(c['tap_x'] - tap_x) < dup_gap for c in found)):
                        continue
                    tap_y = self._bag_icon_tap_y(abs_cy, p, y1, y2)
                    found.append({'slot': self.slot_from_x(tap_x), 'x': tap_x, 'tap_x': tap_x, 'tap_y': tap_y, 'kind': kind, 'seconds': secs, 'text': text, 'priority': prio})
                if found:
                    break
            found.sort(key=lambda c: (c['priority'], c['seconds'] if c['seconds'] is not None else 9999, c['tap_x']))
            return found
        except Exception as e:
            print(f'福袋图标OCR识别异常：{e}')
            return []

    def locate_bag_entry(self):
        """在当前直播间寻找可参与的福袋入口：最多两轮截图+图标 OCR，返回第一个未忽略候选的 tap_x，找不到返回 False。"""
        for attempt in range(2):
            self.operation.wait(1.0)
            print(f'第{attempt + 1}次判定直播间是否存在福袋，共计会判定2次')
            self.operation.capture_screen(self.device_id)
            self.purge_fudai_ignore()
            try:
                candidates = self._get_fudai_candidates_by_ocr()
                self.last_active_candidates = candidates
                usable = [c for c in candidates if not self.is_candidate_ignored(c)]
                if usable:
                    first = usable[0]
                    self.last_find_fudai_time = time.time()
                    print(f"左上角图标OCR命中：{first['text']} → 图标中心({first['tap_x']}, {first['tap_y']})，共{len(usable)}个未忽略候选")
                    return first['tap_x']
            except Exception as exc:
                print(exc)
            if attempt == 0 and self.live_ended():
                print('第1次判定，检测到直播间已关闭')
                return False
        print('本轮未判定到存在福袋')
        return False

    def check_fudai_by_ocr(self):
        """兼容旧调用：返回第一个未忽略 OCR 候选的基准 x；无则 False"""
        self.purge_fudai_ignore()
        cands = self._get_fudai_candidates_by_ocr()
        self.last_active_candidates = cands
        active = [c for c in cands if not self.is_candidate_ignored(c)]
        if active:
            cand = active[0]
            print(f"左上角图标OCR命中：{cand['text']} → 第{cand['slot'] + 1}个槽位")
            return cand['x']
        return False

    def fudai_slot_still_present(self, x):
        """确认目标福袋图标是否仍在：支持不同活动皮肤，采用双帧复查（最多2次截图OCR）防止单帧读糊误判“福袋消失”。

        皮肤无关：福袋图标皮肤随活动变化（袋子/扇子/礼盒），不做固定像素模板过滤；
        第一帧没找到时隔2秒再拍再认一次，两帧都没匹配才判定消失。
        """
        for attempt in range(2):
            try:
                self.operation.capture_screen(self.device_id)
                cands = self._get_fudai_candidates_by_ocr()
                if any((abs(c.get('tap_x', c['x']) - x) < 60 for c in cands)):
                    return True
            except Exception as e:
                print(f'确认福袋仍在时异常（第{attempt + 1}次）：{e}')
            if attempt == 0:
                print(f'第1次未读到 {x} 附近图标标签，2秒后复查一次（防单帧OCR漏读误判消失）')
                self.operation.wait(2)
        return False

    def _to_device_xy(self, x, y):
        """把 1080x2400 基准坐标换算成当前设备分辨率的整数像素。"""
        return (int(x) * self.resolution_ratio_x // 1080,
                int(y) * self.resolution_ratio_y // 2400)

    def crop_screen_region(self, x_top=1, y_top=1, x_bottom=2, y_bottom=2, target='', cut_pic_name=''):
        """按基准 1080x2400 坐标换算到当前分辨率后裁剪截图区域。"""
        left_top = self._to_device_xy(x_top, y_top)
        right_bottom = self._to_device_xy(x_bottom, y_bottom)
        self.operation.crop_region(left_top, right_bottom, target, cut_pic_name)

    def detect_captcha(self):
        """检测当前页面是否存在人机校验：1=滑块图片、2=点选图片、3=人脸识别，未发现返回 False。"""
        prompt_box = profile_value(self, 'captcha_prompt_crop')
        self.operation.crop_region(tuple(prompt_box[:2]), tuple(prompt_box[2:]), '', 'zhibo_yanzheng')
        prompt = self.operation.ocr_region('zhibo_yanzheng', 1)
        for keyword, code, kind in (('验证', 1, '滑动图片'), ('形状相同', 2, '点击图片')):
            if keyword in prompt:
                print('存在{}人机校验，需要等待完成验证.'.format(kind))
                return code
        face_box = profile_value(self, 'captcha_face_crop')
        self.operation.crop_region(tuple(face_box[:2]), tuple(face_box[2:]), '', 'zhibo_yanzheng')
        if '开始检测' in self.operation.ocr_region('zhibo_yanzheng'):
            print('存在人脸识别人机校验，需要等待完成验证.')
            return 3
        return False

    def solve_slider_captcha(self, distance=400):
        """按识别出的缺口距离拖动滑块（单次），随后等待页面响应。"""
        travel = 222 + int(distance) if distance else 622
        end_x = travel * self.resolution_ratio_x // 1080
        self.swipe_room(222, 1444, end_x, 1444, 300)
        print('滑轨滑动{}距离解锁人机验证'.format(distance))
        self.operation.wait(1)

    def handle_captcha(self):
        """处理人机校验：滑块最多温和尝试 captcha_max_swipe_attempts（默认1）次；
        图片点选/人脸/滑块未过则进入“只读等待人工解完自动恢复”，绝不盲点坐标、不闭眼睡满30分钟。

        设计理由：滑块/图片验证本身就是平台筛选机器人的关卡，多次自动尝试失败会拉高风控；
        进入验证态后全程不点击屏幕（保留界面给用户手动完成），每隔数秒只读 OCR 检测验证字样是否消失，
        一旦消失立即返回主流程继续挂机。
        """
        max_swipe_times = max(0, int(self._risk('captcha_max_swipe_attempts', 1) or 0))
        max_wait = self._risk_pos('captcha_manual_max_wait_sec', 1800)
        for _ in range(max_swipe_times):
            rt = self.detect_captcha()
            if not rt:
                return True
            if rt != 1:
                break
            distance = self.compare_captcha_tiles()
            self.solve_slider_captcha(distance)
            self.operation.wait(5)
            if not self.detect_captcha():
                print('滑动后验证码已消失，恢复正常挂机')
                return True
        if not self.detect_captcha():
            return True
        return self._captcha_wait(max_wait)

    def _captcha_wait(self, seconds, wait_for_clear=True):
        """进入人工验证等待：发布 captcha 状态与桌面可见原因，保持心跳；只读轮询验证是否消失，解完立即恢复。

        向后兼容：返回 True 表示验证已解除（或未开启只读等待到点结束），False 表示超时/夜间提前结束仍未解除。
        测试环境或 __new__ 对象缺少 in_night_time 时用安全回退。
        """
        interval = max(3.0, float(self._risk('captcha_check_interval_sec', 8)))
        print(f'进入人工验证保护（只看不点，请直接在手机上完成验证；解完自动恢复，最长等待 {int(seconds)} 秒）')
        self._last_ui_error = '遇到人机验证，已暂停点击；请在手机上手动完成后自动继续'
        self.publish_ui(run_status='captcha', force=True)
        deadline = time.time() + float(seconds)
        last_check = time.time()
        clear_votes = 0
        cleared = False
        try:
            while time.time() < deadline:
                night_fn = getattr(self, 'in_night_time', None)
                if callable(night_fn) and night_fn():
                    print('夜间停跑时间到，结束验证等待')
                    break
                time.sleep(min(2.0, max(0.2, deadline - time.time())))
                self.publish_ui(run_status='captcha', force=False)
                if not wait_for_clear or time.time() - last_check < interval:
                    continue
                last_check = time.time()
                try:
                    rt = self.detect_captcha()
                    if not rt:
                        clear_votes += 1
                        if clear_votes >= 2:
                            cleared = True
                            self.set_action('人工验证已完成，恢复挂机')
                            print('检测到人机验证已消失（连续2次只读确认），立即恢复挂机！')
                            break
                        self.operation.wait(2)
                    else:
                        clear_votes = 0
                except Exception as exc:
                    print(f'验证状态只读检查异常（忽略继续等）：{exc!r}')
        finally:
            self._last_ui_error = ''
            self.publish_ui(run_status='running', force=True)
        return bool(cleared or not wait_for_clear)

    def swipe_room(self, left_up_x=0, left_up_y=0, right_down_x=1080, right_down_y=1500, steps=200):
        """按当前分辨率换算并执行滑动手势：风控开启时对起终点加 ±16px 抖动、时长从 swipe_duration_ms 随机取。"""
        sx, sy = left_up_x, left_up_y
        ex, ey = right_down_x, right_down_y
        if self.risk_config.get('enabled', True):
            wobble = 16
            sx += random.randint(-wobble, wobble)
            sy += random.randint(-wobble, wobble)
            ex += random.randint(-wobble, wobble)
            ey += random.randint(-wobble, wobble)
            duration = self.risk_config.get('swipe_duration_ms', [300, 700])
            try:
                steps = random.randint(int(duration[0]), int(duration[1]))
            except Exception:
                steps = random.randint(300, 700)
        sx = max(0, min(1080, sx)) * self.resolution_ratio_x // 1080
        ex = max(0, min(1080, ex)) * self.resolution_ratio_x // 1080
        sy = max(0, min(2400, sy)) * self.resolution_ratio_y // 2400
        ey = max(0, min(2400, ey)) * self.resolution_ratio_y // 2400
        self.operation.swipe_gesture(self.device_id, sx, sy, ex, ey, steps)

    def safe_tap(self, x=500, y=500, action='general'):
        """统一动作出口：换算坐标后交给设备层点击；危险动作由设备层硬阻断（不受 risk_control.enabled 影响）。"""
        px, py = self._to_device_xy(x, y)
        return self.operation.tap(self.device_id, px, py, action=action)

    def ensure_phone_ready(self):
        """每 60 秒守护：亮屏、抖音前台、直播间；失败尝试恢复。返回 False 表示设备/画面异常。"""
        if not self.risk_config.get('enabled', True):
            return True
        try:
            awake = self.operation.is_screen_awake(self.device_id)
            if awake is False:
                print('守护：检测到手机息屏，尝试唤醒')
                self.operation.wake_screen(self.device_id)
                self.operation.wait(2)
            fg = self.operation.is_douyin_foreground(self.device_id)
            if fg is False:
                print('守护：抖音不在前台，尝试拉起')
                self.operation.launch_app(self.device_id)
                self.operation.wait(5)
            lvl, charging = self.operation.get_battery_info(self.device_id)
            if lvl >= 0:
                print(f"守护：当前电量 {lvl}%{('（充电中）' if charging else '（未充电）')}")
            self.operation.capture_screen(self.device_id)
            if not self.check_in_live_room():
                print('守护：当前不在直播间，执行恢复')
                self.recover_to_live_room()
            if self._last_ui_error and (not self._last_ui_error.startswith('手机电量')):
                self._last_ui_error = ''
            return True
        except Exception as e:
            print(f'守护检查异常：{e}')
            self.bump_stat('errors_recovered')
            return False

    def is_fudai_panel_open(self):
        """启动归一化：基于当前截图判断是否有残留福袋详情面板"""
        p = self.profile if isinstance(getattr(self, 'profile', None), dict) else DEVICE_PROFILE
        try:
            self.operation.capture_screen(self.device_id)
            x1, y1, x2, y2 = p['super_title_crop']
            self.operation.crop_region((x1, y1), (x2, y2), '', 'panel_title_check')
            title = self.operation.ocr_region('panel_title_check', 0)
            if '超级福袋' in title or '团购福袋' in title:
                return True
            nb = p['normal_button_crop']
            self.operation.crop_region((nb[0], nb[1]), (nb[2], nb[3]), '', 'panel_btn_check')
            btn = self.operation.ocr_region('panel_btn_check', 0)
            if '去发表评论' in btn or '立即参与' in btn or '参与抽奖' in btn or ('发表评论' in btn) or ('加入粉丝团' in btn) or ('送出点亮' in btn) or ('已加入粉丝团' in btn):
                return True
            ps1, ps2, ps3, ps4 = p['panel_state_crop']
            self.operation.crop_region((ps1, ps2), (ps3, ps4), '', 'panel_state_check')
            st = self.operation.ocr_region('panel_state_check', 0)
            if '已参与' in st:
                return True
        except Exception as e:
            print(f'判断福袋面板异常：{e}')
        return False

    def normalize_startup(self):
        """启动归一化：保持常亮 -> 回直播间 -> 关闭残留福袋面板 -> 确认直播间"""
        print('=== 启动归一化 ===')
        try:
            self.operation.keep_screen_on(self.device_id)
        except Exception as e:
            print(f'设置常亮失败（忽略）：{e}')
        self.ensure_phone_ready()
        if self.is_fudai_panel_open():
            print('启动归一化：检测到残留福袋详情面板，点击面板外关闭')
            self.close_panel_outside()
            self.operation.wait(1)
        self.operation.capture_screen(self.device_id)
        if not self.check_in_live_room():
            print('启动归一化：不在直播间，调用 recover_to_live_room')
            self.recover_to_live_room()
        self._maybe_anchor_self_check()
        print('=== 启动归一化完成 ===')

    def check_dangerous_popup_and_dismiss(self):
        """检测诱导弹窗/按钮文案（提现/绑卡/开心收下/立即购买/领取等）：只返回/关闭，绝不点击主按钮"""
        pc1, pc2, pc3, pc4 = profile_value(self, 'center_popup_crop')
        try:
            self.operation.capture_screen(self.device_id)
            self.operation.crop_region((pc1, pc2), (pc3, pc4), '', 'popup_center_check')
            text = self.operation.ocr_region('popup_center_check', 0)
            forbidden = self.risk_config.get('forbidden_buttons', [])
            hit = [w for w in forbidden if w and w in text]
            strong_hit = [w for w in hit if w in ('立即购买', '立即提现', '确认支付', '开心收下', '绑定银行卡', '开通会员')]
            if strong_hit or ('领取' in hit and any((k in text for k in ('恭喜', '中奖', '获得')))):
                print(f'检测到高风险中央弹窗（命中：{hit}），仅按返回键关闭，绝不点主按钮')
                self.save_fail_snapshot('dangerous_popup')
                self.bump_stat('popups_dismissed')
                self.operation.press_back(self.device_id)
                self.operation.wait(2)
                return True
        except Exception as e:
            print(f'诱导弹窗检测异常：{e}')
        return False

    def do_random_like_if_needed(self, state):
        """测试模式不自动点赞：当前抖音底部心形可能是送小心心礼物入口。"""
        if self.test_mode or not self.risk_config.get('random_like_enabled', False):
            return
        if not self.risk_config.get('enabled', True):
            return
        now = time.time()
        interval = self._rand_range('random_like_interval_sec', [20, 60])
        if now - state.get('last_like_ts', 0) < interval:
            return
        state['last_like_ts'] = now
        if random.random() < 0.25:
            print('本次点赞随机跳过')
            return
        lx, ly = self.risk_config.get('like_tap_point', (720, 2005))
        self.operation.tap(self.device_id, lx, ly)
        print('正常观看行为：随机点赞一次')

    def check_in_live_room(self, take_screenshot=False):
        """检查当前是否在直播间画面（按当前布局 profile 的区域判定，用于识别误入商城/商品页）"""
        p = self.profile if isinstance(getattr(self, 'profile', None), dict) else DEVICE_PROFILE
        if take_screenshot:
            self.operation.capture_screen(self.device_id)
        cx1, cy1, cx2, cy2 = p['center_popup_crop']
        self.operation.crop_region((cx1, cy1), (cx2, cy2), '', 'live_popup_precheck')
        popup_text = self.operation.ocr_region('live_popup_precheck', 0)
        if any((k in popup_text for k in ('立即购买', '立即提现', '确认支付', '开心收下', '绑定银行卡'))):
            print('中央高风险弹窗优先于直播背景判定')
            return False
        lx1, ly1, lx2, ly2 = p['live_header_crop']
        self.operation.crop_region((lx1, ly1), (lx2, ly2), '', 'live_header_check')
        top = self.operation.ocr_region('live_header_check', 0)
        if '评论' in top and ('AI解析' in top or re.search('评论\\s*\\d', top)):
            return False
        strong_live = '本场点' in top or '场点赞' in top or '官方认证' in top or ('人看过' in top)
        tab_bar_like = '推荐' in top and '关注' in top or (('商城' in top or '团购' in top) and '关注' in top)
        ok_header = strong_live or (not tab_bar_like and '关注' in top and any((k in top for k in ('旗舰', '小时榜', '带货', '榜', '粉丝'))))
        if ok_header:
            self._remember_live_avatar()
            return True
        ix1, iy1, ix2, iy2 = p['live_input_crop']
        self.operation.crop_region((ix1, iy1), (ix2, iy2), '', 'live_input_check')
        t2 = self.operation.ocr_region('live_input_check', 0)
        if any((k in t2 for k in ('说点什么', '聊一聊', '说两句'))):
            if '推荐' in top and '关注' in top:
                return False
            if '搜索' in top:
                return False
            try:
                bar_boxes = self.find_ocr_text_boxes(p['live_feed_bar_crop'], 'live_feed_bar', 0)
                bar_top, bar_bottom = p['live_feed_bar_crop'][1], p['live_feed_bar_crop'][3]
                y_cut = bar_top + (bar_bottom - bar_top) * 0.72
                x_cut = int(p.get('resolution', (1080, 2160))[0]) * 450 // 1080
                feed_counts = [b for b in bar_boxes if b.get('cy', 0) > y_cut and b.get('cx', 0) > x_cut and re.fullmatch('\\d+(?:\\.\\d+)?万?', str(b.get('text', '')).strip())]
                if len(feed_counts) >= 2:
                    print('检测到图文/视频页底部点赞评论计数（非直播间），判定不在直播间')
                    return False
            except Exception:
                pass
            self._remember_live_avatar()
            return True
        return False

    def _remember_live_avatar(self):
        try:
            sig = self.capture_avatar_signature()
            if sig is not None and float(sig.std()) >= 5.0:
                self._last_live_avatar_sig = sig
        except Exception:
            pass

    def try_click_enter_live_button(self):
        """直播预览页（视频上方/中部有“点击进入直播间”按钮）时点击按钮进入直播间；按钮坐标优先 OCR 找框，失败回退 profile 点。"""
        try:
            self.operation.capture_screen(self.device_id)
            ex1, ey1, ex2, ey2 = profile_value(self, 'live_preview_enter_crop')
            boxes = self.find_ocr_text_boxes((ex1, ey1, ex2, ey2), 'live_preview_enter', 0)
            if any('进入直播间' in str(b.get('text') or '') for b in boxes or []):
                ex, ey = profile_value(self, 'enter_live_button_point')
                hit = self.locate_button_by_ocr((ex1, ey1, ex2, ey2), ('点击进入直播间', '进入直播间'), 'live_preview_enter_btn', near=(ex, ey), boxes=boxes)
                if hit:
                    try:
                        ex, ey = int(round(float(hit['cx']))), int(round(float(hit['cy'])))
                    except (KeyError, TypeError, ValueError):
                        pass
                print(f'检测到直播预览页，点击“点击进入直播间”按钮（{ex}, {ey}）')
                self.operation.tap(self.device_id, ex, ey)
                self.operation.wait(4)
                self.operation.capture_screen(self.device_id)
                if self.check_in_live_room():
                    print('已进入直播间')
                    return True
        except Exception as e:
            print(f'点击进入直播间按钮异常：{e}')
        return False

    def _select_live_tab_box(self, boxes, screen_h=None):
        """从顶部标签 OCR 文字框中选出“直播”标签：优先与同排其它标签同一行（cy 最接近同排中位数），
        避免误选“关注”上方悬浮的红色“直播”角标；同一行内精确匹配“直播”优先，仍同分时取更靠下（标签行）者。
        没有任何候选返回 None（调用方回退 profile 默认坐标）。"""
        cands = []
        all_ys = []
        heights = []
        for b in boxes or []:
            if not isinstance(b, dict):
                continue
            cy = None
            try:
                cy = float(b.get('cy'))
            except (TypeError, ValueError):
                pass
            if cy is not None:
                all_ys.append(cy)
                try:
                    h = float(b.get('y2')) - float(b.get('y1'))
                    if h > 0:
                        heights.append(h)
                except (TypeError, ValueError):
                    pass
            text = str(b.get('text', '')).strip()
            if text == '直播':
                cands.append((0, b, cy))
            elif '直播' in text and len(text) <= 3:
                cands.append((1, b, cy))
        if not cands:
            return None
        # 行参考：优先取其它非候选标签框 cy 的中位数（避免只剩角标+标签两个框时中位数落在二者之间）
        cand_ids = set(id(item[1]) for item in cands)
        peer_ys = []
        for b in boxes or []:
            if not isinstance(b, dict) or id(b) in cand_ids:
                continue
            try:
                peer_ys.append(float(b.get('cy')))
            except (TypeError, ValueError):
                continue
        ref_ys = peer_ys or all_ys
        if ref_ys:
            ref_ys = sorted(ref_ys)
            n = len(ref_ys)
            row_y = ref_ys[n // 2] if n % 2 else (ref_ys[n // 2 - 1] + ref_ys[n // 2]) / 2.0
        else:
            row_y = None
        if heights:
            heights.sort()
            row_tol = max(8.0, heights[len(heights) // 2] * 0.6)
        else:
            row_tol = max(12.0, float(screen_h or 2160) * 0.008)

        def _rank(item):
            exact, _box, cy = item
            if cy is None or row_y is None:
                dy, bucket = 1e9, 1
            else:
                dy = abs(cy - row_y)
                bucket = 0 if dy <= row_tol else 1
            return (bucket, exact, round(dy, 1), -cy if cy is not None else 0.0)

        cands.sort(key=_rank)
        return cands[0][1]

    def try_enter_live_from_live_tab(self):
        """首页/视频页顶部有“直播”标签时，点进直播频道并进入第一个直播间（1080x2160 适配）"""
        p = self.profile if isinstance(getattr(self, 'profile', None), dict) else DEVICE_PROFILE
        tx1, ty1, tx2, ty2 = p['top_tabs_crop']
        self.operation.crop_region((tx1, ty1), (tx2, ty2), '', 'top_tabs_check')
        tabs = self.operation.ocr_region('top_tabs_check')
        if '直播' not in tabs:
            return False
        # 顶部标签位置随页面变化（首页“关注/推荐/直播”与精选页“短剧/精选/经验/热点/直播/团购”不同），
        # 用 OCR 找“直播”文字框真实中心再点；多个“直播”框时优先与同排其它标签同一行者（不点角标）；
        # 失败才回退旧首页坐标（见 profile live_tab_fallback_point）。
        tab_x, tab_y = p['live_tab_fallback_point']
        try:
            tab_boxes = self.find_ocr_text_boxes(p['top_tabs_boxes_crop'], 'top_tabs_boxes', 0)
            hit = self._select_live_tab_box(tab_boxes, screen_h=p.get('resolution', (1080, 2160))[1])
            if hit is not None:
                tab_x, tab_y = int(hit['cx']), int(hit['cy'])
        except Exception as exc:
            print(f'顶部“直播”标签定位异常，回退默认坐标：{exc!r}')
        print(f'检测到顶部有“直播”标签，点击进入直播频道（{tab_x}, {tab_y}）')
        self.operation.tap(self.device_id, tab_x, tab_y)
        self.operation.wait(3)
        self.operation.capture_screen(self.device_id)
        ax1, ay1, ax2, ay2 = p['live_tab_avatars_crop']
        self.operation.crop_region((ax1, ay1), (ax2, ay2), '', 'live_tab_avatars')
        avatars = self.operation.ocr_region('live_tab_avatars')
        if '直播中' in avatars or '带货中' in avatars:
            print('直播频道有正在直播的房间，点击第一个头像进入')
            avx, avy = p['live_tab_first_avatar_point']
            self.operation.tap(self.device_id, avx, avy)
        else:
            print('直播频道未识别到直播头像，点击首个预览画面尝试进入')
            pvx, pvy = p['live_tab_first_preview_point']
            self.operation.tap(self.device_id, pvx, pvy)
        self.operation.wait(4)
        self.operation.capture_screen(self.device_id)
        if self.check_in_live_room():
            return True
        if self.try_click_enter_live_button():
            return True
        return False

    def recover_to_live_room(self, max_back=1):
        """保守恢复：优先头像未变保护/危险弹窗/预览页进入按钮；确认不在直播间时走顶部“直播”频道进房（OCR 定位标签），最后才按一次返回键；绝不自动重启抖音。"""
        try:
            self.operation.capture_screen(self.device_id)
            if self.check_in_live_room():
                print('已在直播间画面')
                self.publish_ui(force=True)
                self._maybe_anchor_self_check()
                return True
            cur_sig = self.capture_avatar_signature()
            last_sig = getattr(self, '_last_live_avatar_sig', None)
            if cur_sig is not None and last_sig is not None and (float(cur_sig.std()) >= 5.0):
                diff = float(np.mean(np.abs(cur_sig - last_sig)))
                if diff < 22.0:
                    print('顶部/底部文字识别被挂件遮挡，但主播头像未变，仍判定在原直播间，不执行返回或跳转')
                    self._maybe_anchor_self_check()
                    return True
            if self.check_dangerous_popup_and_dismiss():
                self.operation.capture_screen(self.device_id)
                ok = self.check_in_live_room()
                self.publish_ui(force=True)
                if ok:
                    self._maybe_anchor_self_check()
                return ok
            if self.try_click_enter_live_button():
                self._maybe_anchor_self_check()
                return True
            try:
                if self.try_enter_live_from_live_tab():
                    print('已通过顶部“直播”频道重新进入直播间')
                    self._maybe_anchor_self_check()
                    return True
            except Exception as exc:
                print('尝试直播频道入口异常（忽略）：%r' % exc)
            self.operation.press_back(self.device_id)
            print('确认疑似不在直播间画面，仅按一次返回键（不连按、不重启抖音、不点直播标签）')
            self.operation.wait(2)
            self.operation.capture_screen(self.device_id)
            ok = self.check_in_live_room()
            self.publish_ui(force=True)
            if ok:
                self._maybe_anchor_self_check()
            return ok
        except Exception as exc:
            print('保守恢复异常：%r' % exc)
            return False

    def live_ended(self):
        """读取顶部状态区文字，判断直播间是否已结束。"""
        box = profile_value(self, 'zhibo_status_crop')
        self.operation.crop_region(tuple(box[:2]), tuple(box[2:]), '', 'zhibo_status')
        status_text = self.operation.ocr_region('zhibo_status')
        ended = '已结束' in status_text
        print('当前直播间已关闭' if ended else '当前直播间未判定到关闭')
        return ended

    def read_bag_panel(self, top_y=1000):
        """截取福袋任务条件和倒计时；另提取真实奖品文本到 _last_detail_prize_text。"""
        self._last_detail_prize_text = ''
        p = self.profile
        self.operation.crop_region(tuple(p['super_title_crop'][:2]), tuple(p['super_title_crop'][2:]), '', 'fudai_title')
        title_text = self.operation.ocr_region('fudai_title', 1)
        if title_text.strip() == '':
            title_text, _ = self.operation.ocr_region_multi('fudai_title', modes=(0, 1, 2))
        if '超级福袋' in title_text:
            self.super_fudai = True
            self.tuangou_fudai = False
            self.operation.crop_region(tuple(p['super_countdown_crop'][:2]), tuple(p['super_countdown_crop'][2:]), '', 'fudai_countdown')
            time_text = self.operation.ocr_region('fudai_countdown', 1)
            if self._parse_countdown_text(time_text) is None:
                time_text, _ = self.operation.ocr_region_multi('fudai_countdown', modes=(0, 2, 1))
            self.operation.crop_region(tuple(p['super_content_crop'][:2]), tuple(p['super_content_crop'][2:]), '', 'fudai_content')
            fudai_content_text = self.operation.ocr_region('fudai_content', 1)
            if not fudai_content_text:
                fudai_content_text, _ = self.operation.ocr_region_multi('fudai_content', modes=(0, 2))
            print(f'检测到超级福袋，福袋奖品：{fudai_content_text}')
            self._last_detail_prize_text = fudai_content_text
            print(f'倒计时时间：{time_text}')
            return (fudai_content_text, time_text)
        if '团购福袋' in title_text:
            self.super_fudai = False
            self.tuangou_fudai = True
            self.operation.crop_region(tuple(p['tuangou_countdown_crop'][:2]), tuple(p['tuangou_countdown_crop'][2:]), '', 'fudai_countdown')
            time_text = self.operation.ocr_region('fudai_countdown', 1)
            if self._parse_countdown_text(time_text) is None:
                time_text, _ = self.operation.ocr_region_multi('fudai_countdown', modes=(0, 2, 1))
            self.operation.crop_region(tuple(p['tuangou_content_crop'][:2]), tuple(p['tuangou_content_crop'][2:]), '', 'fudai_content')
            fudai_content_text = self.operation.ocr_region('fudai_content', 1)
            if not fudai_content_text:
                fudai_content_text, _ = self.operation.ocr_region_multi('fudai_content', modes=(0, 2))
            print(f'检测到团购福袋，福袋商品：{fudai_content_text}')
            self._last_detail_prize_text = fudai_content_text
            print(f'倒计时时间：{time_text}')
            return (fudai_content_text, time_text)
        self.super_fudai = False
        self.tuangou_fudai = False
        self.operation.crop_region(tuple(p['normal_unjoined_content_crop'][:2]), tuple(p['normal_unjoined_content_crop'][2:]), '', 'fudai_content')
        self.operation.crop_region(tuple(p['normal_unjoined_countdown_crop'][:2]), tuple(p['normal_unjoined_countdown_crop'][2:]), '', 'fudai_countdown')
        fudai_content_text = self.operation.ocr_region('fudai_content', 1)
        time_text = self.operation.ocr_region('fudai_countdown', 2)
        if self._parse_countdown_text(time_text) is None:
            print('普通福袋倒计时解析为空，尝试居中已参与卡片布局')
            self.operation.crop_region(tuple(p['normal_joined_countdown_crop'][:2]), tuple(p['normal_joined_countdown_crop'][2:]), '', 'fudai_countdown')
            time_text = self.operation.ocr_region('fudai_countdown', 2)
            if self._parse_countdown_text(time_text) is None:
                time_text, _ = self.operation.ocr_region_multi('fudai_countdown', modes=(0, 1, 2))
            self.operation.crop_region(tuple(p['normal_joined_content_crop'][:2]), tuple(p['normal_joined_content_crop'][2:]), '', 'fudai_content')
            fudai_content_text = self.operation.ocr_region('fudai_content', 1)
        print(f'福袋内容：{fudai_content_text}')
        print(f'倒计时时间：{time_text}')
        if p.get('normal_unjoined_prize_crop'):
            pc = tuple(p['normal_unjoined_prize_crop'])
            self.operation.crop_region(pc[:2], pc[2:], '', 'fudai_prize_only')
            prize_only = self.operation.ocr_region('fudai_prize_only', 1)
            if not prize_only:
                prize_only, _ = self.operation.ocr_region_multi('fudai_prize_only', modes=(0, 2))
            self._last_detail_prize_text = (prize_only or '').strip()
            if self._last_detail_prize_text:
                print(f'真实奖品：{self._last_detail_prize_text}')
        return (fudai_content_text, time_text)

    def _extract_btn_watch_seconds(self, btn_text):
        return panel_policy.extract_btn_watch_seconds(btn_text)

    def evaluate_prize_policy(self, info, ftype, lastsecond):
        """奖池准入委托到 panel_policy.evaluate_prize_policy（纯函数，优先级与边界见该模块）。"""
        return panel_policy.evaluate_prize_policy(info, ftype, lastsecond, risk_cfg=self.risk_config, target_keywords=self.target_keywords, skip_keywords=self.skip_keywords)

    def check_task_rows_skip(self, info):
        return panel_policy.check_task_rows_skip(info, risk_cfg=self.risk_config)

    def parse_fudai_panel_items(self, items):
        return panel_policy.parse_panel_items(items)

    def parse_open_fudai_panel(self, items=None):
        if items is None:
            items = self.find_ocr_text_boxes(self.profile.get('panel_parse_crop', (40, 540, 1040, 1995)), 'fudai_panel_parse', 0)
        return self.parse_fudai_panel_items(items)

    def close_any_fudai_dialog(self, info=None):
        """安全关闭福袋底部弹层/居中卡片/红包卡：优先纯关闭X或弹层外区域，全程不按返回键。
        关闭后复核面板是否真的收起，避免残留面板遮挡后续开奖识别。"""
        try:
            if info is None or (info.get('kind') == 'none' and (not info.get('btn_text'))):
                self.operation.capture_screen(self.device_id)
                info = self.parse_open_fudai_panel()
            if info.get('kind') == 'red_packet':
                rx, ry = profile_value(self, 'red_packet_close_point')
                hit = self.locate_close_button((rx, ry), context='red_packet_close')
                if hit:
                    rx, ry = hit['x'], hit['y']
                self.safe_click_point(rx, ry, action='close_result', context='red_packet_close')
                self.operation.wait(1.2)
            elif info.get('is_centered'):
                cx, cy = profile_value(self, 'centered_card_close_point')
                hit = self.locate_close_button((cx, cy), context='centered_card_close')
                if hit:
                    cx, cy = hit['x'], hit['y']
                self.safe_click_point(cx, cy, action='close_result', context='centered_card_close')
                self.operation.wait(1.2)
            self.close_panel_outside()
            try:
                self.operation.capture_screen(self.device_id)
                still = self.parse_open_fudai_panel()
                if still.get('is_panel'):
                    print('福袋面板关闭后仍存在，改点更靠上的面板外区域并复核')
                    rtx, rty = profile_value(self, 'close_panel_retry_point')
                    self.safe_click_point(rtx, rty, action='close_panel', half_w=60, half_h=30, context='close_panel_retry')
                    self.operation.wait(1.2)
                    self.operation.capture_screen(self.device_id)
                    if self.parse_open_fudai_panel().get('is_panel'):
                        print('面板仍未关闭，交由后续循环继续处理（不盲点面板内按钮）')
            except Exception as exc:
                print('面板关闭复核异常（忽略）：%r' % exc)
        except Exception as exc:
            print('安全关闭福袋弹层异常：%r' % exc)

    def complete_fanclub_drawer_1diamond(self):
        """从福袋面板点“送出点亮粉丝团”后弹出的官方1钻粉丝团灯牌抽屉：只选1钻卡送一次，绝不充值、不按返回键。"""
        cd_left = self.fanclub_host_cooldown_left()
        if cd_left > 0:
            print(f'同一主播粉丝团花钻冷却中（剩余约 {cd_left / 3600:.1f} 小时），不进入送礼抽屉')
            return False
        if getattr(self, '_fanclub_draw_spent', 0) >= 1:
            print('本福袋已花过 1 钻加入粉丝团，不再重复赠送')
            return False
        if self.fanclub_coin_budget_left() <= 0:
            print('今日粉丝团花钻已达上限，不再送礼')
            return False
        p = self.profile if isinstance(getattr(self, 'profile', None), dict) else DEVICE_PROFILE
        close_x, close_y = p['panel_outside_close_point']
        self.operation.capture_screen(self.device_id)
        items = self.find_ocr_text_boxes(p['fanclub_drawer_crop'], 'fanclub_drawer_ocr', 0)
        full = ''.join((i.get('text', '') for i in items))
        if '充值' in full and ('抖币' in full or '钻石' in full or '立即充值' in full) or '余额不足' in full or '微信支付' in full or ('支付宝' in full):
            print('1钻粉丝团抽屉检测到充值/余额不足/现金支付，点外部关闭且不送礼')
            self.safe_click_point(close_x, close_y, action='general', half_w=60, half_h=30, context='drawer_close_refuse')
            self.operation.wait(1.5)
            return False
        sends = [b for b in items if str(b.get('text', '')).strip() == '赠送' and b.get('cy', 0) > 1500]
        if not sends:
            print('点击粉丝团入口后未出现“赠送”送礼抽屉（可能已直接加入），按已执行处理')
            return True
        prices = []
        for b in items:
            m = re.fullmatch('\\s*(\\d+)\\s*钻\\s*', str(b.get('text', '')))
            if m:
                prices.append((int(m.group(1)), b))
        one_prices = [b for val, b in prices if val == 1 and b.get('cy', 0) < 1850]
        if not one_prices:
            print('未在抽屉中确认到明确的 1钻 卡片，点外部关闭不送礼')
            self.safe_click_point(close_x, close_y, action='general', half_w=60, half_h=30, context='drawer_close_no1')
            self.operation.wait(1.5)
            return False
        one_prices.sort(key=lambda b: (round(b['cy'] / 150), b['cx']))
        card = one_prices[0]
        card_tap_y = max(int(p['fanclub_card_tap_min_y']), int(card['cy']) + int(p['fanclub_card_tap_dy']))
        self.operation.tap(self.device_id, int(card['cx']), card_tap_y, action='fanclub_join')
        self.operation.wait(1)
        self.operation.capture_screen(self.device_id)
        items2 = self.find_ocr_text_boxes(p['fanclub_drawer_crop'], 'fanclub_drawer_ocr', 0)
        send2 = next((b for b in items2 if str(b.get('text', '')).strip() == '赠送' and b.get('cy', 0) > 1500), None)
        if not send2:
            print('重新读取抽屉时未找到“赠送”按钮，点外部关闭不送礼（不用旧坐标盲点）')
            self.safe_click_point(close_x, close_y, action='general', half_w=60, half_h=30, context='drawer_close_nosend')
            self.operation.wait(1.5)
            return False
        # 先记账再点击：点击后进程被杀/崩溃也不会漏记这一次花钻（宁可额度多扣一次，也不穿透日上限）
        self._fanclub_coin_spent_count = int(getattr(self, '_fanclub_coin_spent_count', 0) or 0) + 1
        self._fanclub_draw_spent = int(getattr(self, '_fanclub_draw_spent', 0) or 0) + 1
        self.inc_fanclub_coin_spent()
        self.operation.tap(self.device_id, int(send2['cx']), int(send2['cy']), action='fanclub_coin')
        print(f"已在福袋粉丝团1钻抽屉选中1钻卡并点击一次“赠送”（{int(send2['cx'])}, {int(send2['cy'])}）")
        self.operation.wait(2.5)
        self.safe_click_point(close_x, close_y, action='general', half_w=60, half_h=30, context='drawer_close_after_send')
        self.operation.wait(1.5)
        try:
            self.operation.capture_screen(self.device_id)
            verify_items = self.find_ocr_text_boxes(p['fanclub_dialog_crop'], 'fanclub_dialog_ocr', 0)
            decision = self.decide_fanclub_dialog(verify_items)
            if decision.get('action') == 'already_joined':
                print('确认粉丝团已加入（抽屉赠送后核验通过）')
                return True
        except Exception as exc:
            print('抽屉送礼后核验异常：%r' % exc)
        print('抽屉送礼后未确认到“已加入粉丝团/已达成”，按已发动作记录，不重复赠送')
        return None

    def perform_watch_session(self, info):
        """看播任务实际观看：收起面板留在当前直播间观看指定秒数，随后重新打开福袋面板核验。

        边界：
          - 目标时长不超过 max_watch_task_minutes*60（准入阶段已过滤，这里再兜底）；
          - 看播期间不离开当前直播间、不刷推荐流、不点礼物；只做轻量亮屏/前台守护和周期直播间复核；
          - 若已有其他 pending 福袋距开奖 ≤35 秒，立即中断本轮看播去盯开奖（避免错过已参与福袋的开奖窗口），
            返回 'interrupted_draw'；否则看完并重开面板返回 'done'。
        """
        max_sec = float(self._risk('max_watch_task_minutes', 10)) * 60
        target = max(15, int(info.get('watch_remaining_sec') or 0))
        target = min(target + 15, max_sec)
        interval = max(10, self._risk_int('watch_poll_interval_sec', 20))
        self.close_any_fudai_dialog(info)
        end_ts = time.time() + target
        print(f'开始执行看播任务：本段目标观看 {target} 秒（约 {target / 60:.1f} 分钟），保持在当前直播间')
        self._watch_interrupted_draw = False
        last_live_check = time.time()
        while time.time() < end_ts:
            now = time.time()
            pend_ref = getattr(self, '_active_pending_list', None) or []
            urgent = [p for p in pend_ref if float(p.get('draw_ts') or 0) - now <= 35]
            if urgent:
                print(f'已有 {len(urgent)} 个待开奖福袋将在 35 秒内开奖，优先转入开奖窗口，本福袋先登记疑似参与')
                self._watch_interrupted_draw = True
                return 'interrupted_draw'
            step = min(interval, max(1.0, end_ts - now))
            chunk_left = step
            while chunk_left > 0:
                c = min(5.0, chunk_left)
                time.sleep(c)
                chunk_left -= c
                self.publish_ui(run_status='running', force=False)
            try:
                if self.operation.is_screen_awake(self.device_id) is False:
                    print('看播期间检测到息屏，唤醒屏幕')
                    self.operation.wake_screen(self.device_id)
                    self.operation.wait(2)
                if not self.operation.is_douyin_foreground(self.device_id):
                    print('看播期间检测到抖音不在前台，重新拉起')
                    self.operation.launch_app(self.device_id)
                    self.operation.wait(4)
            except Exception as exc:
                print(f'看播守护检查异常（忽略继续计时）：{exc!r}')
            if time.time() - last_live_check >= 60:
                last_live_check = time.time()
                self.operation.capture_screen(self.device_id)
                if not self.check_in_live_room():
                    print('看播期间不在直播间画面，执行恢复以继续累计看播')
                    self.recover_to_live_room()
                    self.operation.wait(2)
            remain = int(end_ts - time.time())
            self.set_action('看播任务进行中：本段还剩约 %d 秒' % max(0, remain))
            print(f'看播进行中：本段还剩约 {max(0, remain)} 秒')
        tap = getattr(self, '_current_candidate_tap', None)
        if tap:
            self.operation.tap(self.device_id, int(tap[0]), int(tap[1]), action='open_fudai')
            self.operation.wait(2.2)
        self.set_action('看播本段完成，核验参与状态')
        return 'done'

    def run_fudai_participation(self, lastsecond=None):
        """统一普通/超级福袋任务循环：按底部真实按钮和任务达成状态逐轮推进，已发出的部分动作绝不丢弃。

        任务处理顺序：粉丝团（1钻保护内）→ 发表评论 → 看播任务（真实观看）→ 参与抽奖/关注等免费按钮。
        评论后若看播/粉丝团仍未达成，会安全重开面板继续补做，直到全部达成或看播完成核验。
        """
        p = self.profile if isinstance(getattr(self, 'profile', None), dict) else DEVICE_PROFILE
        acted_any = False
        gift_sent_once = False
        fanclub_attempts = 0
        comment_attempted = False
        watch_done = False
        clicked_task_keys = set()
        need_fanclub_followup = False
        reopen_left = 3
        self._watch_interrupted_draw = False
        info = None
        for _ in range(14):
            self.operation.capture_screen(self.device_id)
            info = self.parse_open_fudai_panel()
            if not info['is_panel']:
                tap = getattr(self, '_current_candidate_tap', None)
                if need_fanclub_followup and reopen_left > 0 and tap:
                    reopen_left -= 1
                    need_fanclub_followup = False
                    print(f'详情已自动关闭，重新点开图标补做剩余任务（坐标 {int(tap[0])}, {int(tap[1])}，剩余重开次数 {reopen_left}）')
                    self.operation.tap(self.device_id, int(tap[0]), int(tap[1]), action='open_fudai')
                    self.operation.wait(2.2)
                    continue
                print('福袋详情面板已关闭（可能一键评论自动收起）')
                break
            self.super_fudai = info['kind'] == 'super'
            self.tuangou_fudai = info['kind'] == 'tuangou'
            if info.get('expected_comment') and len(info['expected_comment']) >= 2:
                self._expected_comment = info['expected_comment']
            btn_text = info['btn_text'] or ''
            btn_norm = re.sub('\\s+', '', btn_text)
            bx, by = self.resolve_panel_button_point(info)
            print(f"统一参与循环读取按钮：{btn_text} @({bx}, {by})；粉丝团未达成={info['fanclub_unmet']}")
            if btn_norm in ('已参与', '已加入粉丝团') or '参与成功' in btn_norm or '等待开奖' in btn_norm or ('任务已完成' in info['tasks_text']) or ('请勿离开直播间' in btn_norm):
                print('面板明确显示已参与/任务已完成')
                self.close_any_fudai_dialog(info)
                if acted_any:
                    self._attend_action_sent = True
                else:
                    self._attend_already_participated = True
                return True
            cond = self.match_skip_condition(btn_text)
            if cond or '开通店铺会员' in btn_text:
                print(f"底部按钮命中明确跳过条件（{cond or '店铺会员'}）")
                if acted_any:
                    break
                self.close_any_fudai_dialog(info)
                return 'skip'
            if '粉丝团' in btn_norm and '已加入' not in btn_norm:
                fanclub_attempts += 1
                if fanclub_attempts > 3:
                    print('粉丝团加入尝试3次仍未显示达成，停止重试转入参与核验')
                    break
                if '送出' in btn_norm or ('点亮' in btn_norm and '加入' not in btn_norm):
                    self.operation.tap(self.device_id, int(bx), int(by), action='fanclub_join')
                    print('从福袋面板内点击“送出点亮粉丝团”，进入官方1钻灯牌处理')
                    self.operation.wait(2)
                    ok_fc = self.complete_fanclub_drawer_1diamond()
                    if ok_fc and (not gift_sent_once):
                        gift_sent_once = True
                else:
                    ok_fc = self.handle_fanclub_join_click(bx, by)
                if ok_fc is True or ok_fc is None:
                    self._attend_action_sent = True
                    acted_any = True
                elif ok_fc is False and (not acted_any):
                    print('粉丝团加入被明确拒绝或无法确认，停止本次粉丝团重试')
                    break
                elif ok_fc is False:
                    print('粉丝团加入未成功，但此前已发出参与动作，转入参与核验')
                    break
                self.operation.wait(1)
                continue
            if '发表评论' in btn_text and '已' not in btn_text:
                if comment_attempted:
                    print('评论此前已发送过，面板仍显示发表评论按钮，不再重复发送')
                    break
                comment_attempted = True
                if info.get('fanclub_unmet') or info.get('watch_unmet'):
                    need_fanclub_followup = True
                self._expected_comment = info.get('expected_comment') or getattr(self, '_expected_comment', '')
                self.operation.tap(self.device_id, int(bx), int(by), action='send_comment')
                self._attend_action_sent = True
                acted_any = True
                if '一键发表评论' in btn_text:
                    print('点击超级福袋一键发表评论')
                    self.operation.wait(2.5)
                    continue
                print('点击去发表评论，等待输入框出现后用 OCR 定位“发送”按钮')
                self.operation.wait(2)
                self.operation.capture_screen(self.device_id)
                try:
                    send_boxes = self.find_ocr_text_boxes(p['comment_send_crop'], 'comment_send_btn', 0)
                    sb = next((b for b in send_boxes if str(b.get('text', '')).strip() in ('发送', '发送评论') or str(b.get('text', '')).strip() == '发送'), None)
                except Exception:
                    sb = None
                sx, sy = (int(sb['cx']), int(sb['cy'])) if sb else p['comment_send_fallback_point']
                self.operation.tap(self.device_id, sx, sy, action='send_comment')
                print(f'点击发送评论按钮：({sx}, {sy})')
                self.operation.wait(2.5)
                continue
            is_watch_btn = any((k in btn_norm for k in ('开始观看', '开始看播', '继续观看', '还需看播')))
            if info.get('watch_unmet') or is_watch_btn:
                if watch_done and is_watch_btn:
                    print('已完成一轮看播，面板仍提示看播未完成，停止重复看播转入核验')
                    break
                if is_watch_btn and '还需看播' not in btn_norm:
                    key = ('watch_start', btn_norm, int(bx), int(by))
                    if key not in clicked_task_keys:
                        clicked_task_keys.add(key)
                        self.operation.tap(self.device_id, int(bx), int(by), action='send_comment')
                        self._attend_action_sent = True
                        acted_any = True
                        print(f'已点击“{btn_text}”启动看播任务')
                        self.operation.wait(1.5)
                watch_done = True
                w_res = self.perform_watch_session(info)
                acted_any = True
                self._attend_action_sent = True
                if w_res == 'interrupted_draw':
                    self._watch_interrupted_draw = True
                    return True
                continue
            if '参与抽奖' in btn_text or '立即参与' in btn_text or ('关注' in btn_text and '已关注' not in btn_text):
                key = ('task', btn_norm, int(bx), int(by))
                if key in clicked_task_keys:
                    print(f'按钮“{btn_text}”本轮已点击过且面板未变化，停止重复点击')
                    break
                clicked_task_keys.add(key)
                self.operation.tap(self.device_id, int(bx), int(by), action='send_comment')
                self._attend_action_sent = True
                acted_any = True
                self.operation.wait(2)
                continue
            if info.get('fanclub_unmet') and fanclub_attempts < 2 and ('加入' in btn_text or '粉丝团' in btn_text):
                ok_fc = self.handle_fanclub_join_click(bx, by)
                fanclub_attempts += 1
                if ok_fc is True or ok_fc is None:
                    acted_any = True
                    self._attend_action_sent = True
                else:
                    break
                continue
            break
        if self.is_fudai_panel_open():
            self.close_panel_outside()
        if acted_any:
            self._attend_action_sent = True
            return True
        return False

    def join_bag(self, lastsecond=None):
        """状态机包装：执行统一任务循环，核验为 joined/suspected 时均进入待开奖跟踪，绝不丢弃已发评论的福袋。"""
        self._attend_action_sent = False
        self._attend_already_participated = False
        self._attend_status = 'unknown'
        self._participation_evidence = ''
        self._expected_comment = getattr(self, '_panel_expected_comment', '') or ''
        try:
            legacy_result = self.run_fudai_participation(lastsecond)
        except Exception as exc:
            print('参与流程异常，禁止立即重发评论：%r' % exc)
            if self._attend_action_sent:
                self._attend_status = self.verify_participation()
                return True
            self._attend_status = 'unknown'
            self._participation_evidence = '参与动作前发生异常: %r' % exc
            return False
        if getattr(self, '_watch_interrupted_draw', False):
            self._attend_status = 'suspected'
            self._participation_evidence = '看播中因临近其他福袋开奖暂停，先按已发动作登记跟踪'
            print('参与状态判定：suspected | ' + self._participation_evidence)
            return True
        if legacy_result == 'skip':
            self._attend_status = 'not_joined'
            self._participation_evidence = '明确不满足条件或主动跳过'
        elif not self._attend_action_sent:
            self._attend_status = 'joined' if legacy_result is True else 'not_joined'
            self._participation_evidence = '已有参与状态' if legacy_result is True else '未发出参与动作'
        elif lastsecond is not None and float(lastsecond) <= float(self._risk('fast_register_before_draw_sec', 150)):
            self._attend_status = 'suspected'
            self._participation_evidence = '动作已发送，短倒计时优先进入开奖窗口（延后核验）'
            print('参与状态判定：suspected（短倒计时立即入待开奖，延后核验） | 剩余 %ss' % lastsecond)
            return True
        else:
            self._attend_status = self.verify_participation(legacy_result)
        print('参与状态判定：%s | %s' % (self._attend_status, self._participation_evidence))
        return legacy_result

    def verify_participation(self, legacy_result=None):
        """点击后的证据核验；不允许通过再次发表评论来“验证”。评论上屏有延迟，最多重试3次。"""
        evidence = []
        explicit = False
        full_text = ''
        try:
            expected = normalize_prize(getattr(self, '_expected_comment', ''))
            explicit_words = ('参与成功', '已参与', '等待开奖', '请勿离开直播间', '任务已完成')
            for attempt in range(3):
                self.operation.capture_screen(self.device_id)
                full_text = self.operation.ocr_region('screenshot', 0) or ''
                if any((word in full_text for word in explicit_words)):
                    evidence.append('页面出现明确参与/任务达成状态')
                    explicit = True
                    break
                if '已达成' in full_text and '未达成' not in full_text and any((k in full_text for k in ('参与条件', '参与任务', '福袋', '任务'))):
                    evidence.append('页面任务均显示已达成')
                    explicit = True
                    break
                normalized_screen = normalize_prize(full_text)
                if len(expected) >= 4 and (expected in normalized_screen or expected[:8] in normalized_screen):
                    evidence.append('直播评论区域出现本次预填评论')
                    explicit = True
                    break
                if attempt < 2:
                    self.operation.wait(1.5)
            if not explicit:
                if not self.is_fudai_panel_open():
                    evidence.append('详情面板已关闭')
                    for candidate in self._get_fudai_candidates_by_ocr():
                        if candidate.get('slot') == getattr(self, '_current_candidate_slot', None) and candidate.get('kind') == 'participated':
                            evidence.append('图标显示已参与')
                            explicit = True
                            break
                elif '未达成' in full_text:
                    evidence.append('面板仍显示未达成，但不重复发送')
            self._participation_evidence = '；'.join(evidence) or '动作已发送，OCR证据不足'
        except Exception as exc:
            self._participation_evidence = '动作已发送，验证异常: %r' % exc
        if explicit:
            return 'joined'
        return 'suspected'

    def _get_room_stats(self):
        rs = getattr(self, '_room_stats', None)
        if not isinstance(rs, dict):
            rs = {'enter_ts': time.time(), 'joins': 0}
            self._room_stats = rs
        return rs

    def room_join_quota_left(self):
        """同房间剩余可新参与次数：max_joins_per_room<=0 表示不限。"""
        limit = int(self._risk('max_joins_per_room', 2) or 0)
        if limit <= 0:
            return True
        return int(self._get_room_stats().get('joins', 0) or 0) < limit

    def room_dwell_exceeded(self):
        limit_min = float(self._risk('room_max_dwell_min', 15) or 0)
        if limit_min <= 0:
            return False
        dwell = time.time() - float(self._get_room_stats().get('enter_ts', time.time()) or time.time())
        return dwell >= limit_min * 60

    def should_random_skip(self, preexisting=False):
        if not self.risk_config.get('enabled', True) or preexisting:
            return False
        if getattr(self, '_in_preswitch_check', False):
            return False
        if time.time() < getattr(self, '_manual_room_until', 0):
            return False
        return random.random() < float(self._risk('skip_rate', 0.15))

    def required_min_remaining(self, ftype, content_text=''):
        return panel_policy.required_min_remaining(ftype, content_text, risk_cfg=self.risk_config)

    def strip_comment_from_cond(self, content_text, expected_comment):
        return panel_policy.strip_comment_from_cond(content_text, expected_comment)

    def match_skip_condition(self, text):
        return panel_policy.match_skip_condition(text, risk_cfg=self.risk_config)

    def find_ocr_text_boxes(self, crop_box, picname, change_color=0):
        """OCR 并返回带原图绝对坐标的文字块列表，用于精确点击弹窗里的目标按钮。"""
        x1, y1, x2, y2 = crop_box
        self.operation.crop_region((x1, y1), (x2, y2), '', picname)
        src = os.path.join(self.data_dir, 'pic', picname + '.png')
        with Image.open(src) as im:
            img = im.convert('L')
            if change_color == 1:
                img = img.point(lambda p: 0 if p < 128 else 255)
            arr = np.array(img)
        result = self.operation.ocr.ocr(arr)
        items = []
        for item in result[0] if result and result[0] else []:
            try:
                box = item[0]
                text = str(item[1][0]).strip()
                xs = [float(p[0]) for p in box]
                ys = [float(p[1]) for p in box]
                items.append({'text': text, 'cx': x1 + sum(xs) / len(xs), 'cy': y1 + sum(ys) / len(ys),
                              'x1': x1 + min(xs), 'y1': y1 + min(ys), 'x2': x1 + max(xs), 'y2': y1 + max(ys)})
            except Exception:
                continue
        return items

    def locate_button_by_ocr(self, crop_box, keywords, picname, prefer='lowest', near=None, boxes=None):
        """关键按钮 OCR 找框：在 crop_box 里按文字匹配关键词，返回文字框字典（含 cx/cy/x1/y1/x2/y2）或 None。

        匹配优先级：完全相等 > 包含；单字符关键词（如 x/×）只做完全匹配，避免误命中普通正文。
        多个候选时优先离 near 最近，其次按 prefer（lowest=最靠下 / highest=最靠上 / rightmost=最靠右）。
        boxes 可由调用方传入已 OCR 的结果（省一次 OCR）；异常返回 None，由调用方回退 profile 固定点。
        """
        kws = [str(k).strip() for k in (keywords or []) if str(k).strip()]
        if not kws:
            return None
        if boxes is None:
            try:
                boxes = self.find_ocr_text_boxes(crop_box, picname, 0)
            except Exception as exc:
                print(f'按钮 OCR 找框异常（{picname}）：{exc!r}')
                return None
        ranked = []
        for b in boxes or []:
            if not isinstance(b, dict):
                continue
            text = re.sub(r'\s+', '', str(b.get('text') or ''))
            if not text:
                continue
            rank = None
            for k in kws:
                if text == k:
                    rank = 0
                    break
            if rank is None:
                for k in kws:
                    if len(k) >= 2 and k in text:
                        rank = 1
                        break
            if rank is None:
                continue
            try:
                cx, cy = float(b.get('cx')), float(b.get('cy'))
            except (TypeError, ValueError):
                continue
            ranked.append((rank, b, cx, cy))
        if not ranked:
            return None
        if near is not None:
            try:
                nx, ny = float(near[0]), float(near[1])
                ranked.sort(key=lambda item: (item[0], (item[2] - nx) ** 2 + (item[3] - ny) ** 2))
            except (TypeError, ValueError, IndexError):
                near = None
        if near is None:
            if prefer == 'highest':
                ranked.sort(key=lambda item: (item[0], item[3]))
            elif prefer == 'rightmost':
                ranked.sort(key=lambda item: (item[0], -item[2]))
            else:
                ranked.sort(key=lambda item: (item[0], -item[3]))
        return ranked[0][1]

    def locate_close_button(self, fallback_point, context='', keywords=None, crop_key='result_dialog_ocr_crop'):
        """开奖结果/弹窗的关闭或确认按钮 OCR 找框：返回 {'x','y','text'} 或 None。

        在弹窗中部区域（profile 的 result_dialog_ocr_crop）找“×/关闭/我知道了/确定”等文字框，
        多个候选取离 profile 固定点最近的一个；找不到/异常返回 None，调用方回退 profile 固定点。
        点击仍由调用方走 safe_click_point 安全网关。
        """
        try:
            crop = tuple(profile_value(self, crop_key))
        except Exception:
            return None
        picname = 'close_btn_' + (re.sub(r'[^0-9A-Za-z_]+', '_', str(context or 'dialog'))[:32] or 'dialog')
        hit = self.locate_button_by_ocr(crop, keywords or CLOSE_BUTTON_KEYWORDS, picname, near=fallback_point)
        if not hit:
            return None
        try:
            found = {'x': int(round(float(hit['cx']))), 'y': int(round(float(hit['cy']))), 'text': str(hit.get('text') or '')}
        except (KeyError, TypeError, ValueError):
            return None
        print(f"关闭按钮 OCR 找框命中：{found['text']!r} ({found['x']},{found['y']}) context={context or '-'}")
        return found

    def resolve_panel_button_point(self, info):
        """福袋面板动作按钮坐标：优先用面板解析出的 OCR 文字框中心；缺失时对底部按钮区再 OCR 找框；
        仍找不到则回退 profile 的 fudai_default_button_point。"""
        button = info.get('button') if isinstance(info, dict) else None
        if isinstance(button, (tuple, list)) and len(button) >= 3:
            try:
                return int(button[1]), int(button[2])
            except (TypeError, ValueError):
                pass
        default = tuple(profile_value(self, 'fudai_default_button_point'))
        btn_text = str((info.get('btn_text') if isinstance(info, dict) else '') or '').strip()
        if btn_text:
            try:
                crop = tuple(profile_value(self, 'normal_button_crop'))
            except Exception:
                crop = None
            if crop:
                hit = self.locate_button_by_ocr(crop, (btn_text,), 'panel_action_btn', near=default)
                if hit:
                    try:
                        return int(round(float(hit['cx']))), int(round(float(hit['cy'])))
                    except (KeyError, TypeError, ValueError):
                        pass
        return default

    def decide_fanclub_dialog(self, items):
        return panel_policy.decide_fanclub_dialog(items)

    def is_super_fanclub_button(self, btn_text):
        """识别超级福袋底部粉丝团加入类按钮，兼容“购物粉丝团/直播粉丝团/并关注主播”等插字或变体。"""
        t = btn_text or ''
        if '粉丝团' not in t and '灯牌' not in t:
            return False
        if '已加入' in t or '送出' in t or '已达成' in t:
            return False
        return True

    def handle_fanclub_join_click(self, click_x, click_y):
        """点击福袋面板内的加入入口并处理二次确认；全程不按返回键，不点礼物“赠送”。

        返回 True=确认已加入，False=明确被拒绝/未确认，None=点击已发出但未确认到结果。
        """
        p = self.profile if isinstance(getattr(self, 'profile', None), dict) else DEVICE_PROFILE
        cd_left = self.fanclub_host_cooldown_left()
        if cd_left > 0:
            print(f'同一主播粉丝团花钻冷却中（剩余约 {cd_left / 3600:.1f} 小时），跳过本主播花钻加入')
            return False
        spent_total = int(getattr(self, '_fanclub_coin_spent_count', 0) or 0)
        coin_cap = self._risk_int('fanclub_daily_coin_limit', 20)
        if spent_total >= coin_cap:
            print(f'本进程累计粉丝团1钻支出已达保护上限{coin_cap}次，不再花钻加入')
            return False
        if getattr(self, '_fanclub_draw_spent', 0) >= 1:
            print('本福袋已花过 1 钻加入粉丝团，不再重复确认')
            return False
        self.operation.tap(self.device_id, int(click_x), int(click_y), action='fanclub_join')
        print(f'已点击福袋面板内“加入”按钮（{int(click_x)}, {int(click_y)}），检查加入结果')
        self.operation.wait(2)
        last_full = ''
        for _ in range(3):
            self.operation.capture_screen(self.device_id)
            items = self.find_ocr_text_boxes(p['fanclub_dialog_crop'], 'fanclub_dialog_ocr', 0)
            last_full = ''.join((str(i.get('text', '')) for i in items))
            decision = self.decide_fanclub_dialog(items)
            if decision['action'] == 'already_joined':
                print('确认福袋面板显示“已达成/已加入粉丝团”，加入成功')
                return True
            panel = self.parse_fudai_panel_items(items)
            if panel.get('is_panel') and (not panel.get('fanclub_unmet')) and ('已达成' in last_full or '已加入' in last_full):
                print('确认福袋面板粉丝团任务行已达成，加入成功')
                return True
            if decision['action'] == 'confirm':
                if spent_total >= coin_cap or self.fanclub_coin_budget_left() <= 0 or getattr(self, '_fanclub_draw_spent', 0) >= 1:
                    print('粉丝团花钻已达保护上限/本福袋已花过，不再确认')
                    return False
                # 先记账再点击：点击后进程被杀/崩溃也不会漏记这一次花钻（宁可额度多扣一次，也不穿透日上限）
                self._fanclub_coin_spent_count = spent_total + 1
                spent_total += 1
                self._fanclub_draw_spent = int(getattr(self, '_fanclub_draw_spent', 0) or 0) + 1
                self.inc_fanclub_coin_spent()
                self.operation.tap(self.device_id, decision['x'], decision['y'], action='fanclub_coin')
                print(f"已确认花不超过1抖币加入粉丝团：点击“{decision['text']}”（{decision['x']}, {decision['y']}）")
                self.operation.wait(2)
                for _v in range(2):
                    self.operation.capture_screen(self.device_id)
                    v_items = self.find_ocr_text_boxes(p['fanclub_dialog_crop'], 'fanclub_dialog_ocr', 0)
                    v_full = ''.join((str(i.get('text', '')) for i in v_items))
                    v_dec = self.decide_fanclub_dialog(v_items)
                    v_panel = self.parse_fudai_panel_items(v_items)
                    if v_dec.get('action') == 'already_joined' or (v_panel.get('is_panel') and (not v_panel.get('fanclub_unmet')) and ('已达成' in v_full or '已加入' in v_full)):
                        print('确认粉丝团已加入（花钻确认后核验通过）')
                        return True
                    self.operation.wait(1.2)
                print('已点击1钻确认但暂未核验到“已加入/已达成”，不重复点击，交由后续核验')
                return None
            if decision['action'] in ('refuse', 'close_only'):
                print('关闭粉丝团二次弹层（不按返回键、不充值、不送礼）：' + decision['reason'])
                fx, fy = p['panel_outside_close_point']
                self.safe_click_point(fx, fy, action='general', half_w=60, half_h=30, context='fanclub_dialog_close')
                self.operation.wait(2)
                return False
            self.operation.wait(1)
        print('加入粉丝团后未确认到明确结果，不按返回键、不重复点击；OCR=' + (last_full or '空')[:160])
        return None

    def try_fanclub_from_fudai_panel(self, attend_button_text, close_fn):
        """在福袋详情面板里找“加入粉丝团”行右侧的加入按钮；绝不点底部送礼按钮。

        返回 None 表示当前没有未完成的粉丝团任务；'done' 表示已完成加入；'skip' 表示不能按规则完成需跳过。
        """
        try:
            items = self.find_ocr_text_boxes(profile_value(self, 'fudai_fanclub_rows_crop'), 'fudai_fanclub_rows', 0)
        except Exception as exc:
            print('读取福袋粉丝团任务行异常：%r' % exc)
            items = []
        rows = [b for b in items if ('粉丝团' in b['text'] or '灯牌' in b['text']) and '已加入' not in b['text'] and (b['cy'] < 1800)]
        unmet = []
        for row in rows:
            done = any((('已达成' in o['text'] or '已加入' in o['text']) and abs(o['cy'] - row['cy']) < 42 and (o['cx'] > 650) for o in items))
            if not done:
                unmet.append(row)
        if not unmet:
            if '粉丝团' in (attend_button_text or '') and '已' in attend_button_text:
                close_fn()
                return 'done'
            return None
        target = None
        for b in items:
            if b['cx'] > 680 and abs(b['cy'] - unmet[0]['cy']) < 45 and ('加入' in b['text']) and ('未' not in b['text']) and ('已' not in b['text']):
                target = (int(b['cx']), int(b['cy']))
                break
        if target is None and self.is_super_fanclub_button(attend_button_text):
            target = tuple(profile_value(self, 'fanclub_panel_fallback_point'))
        if target is None:
            print('福袋任务行内没有直接“加入”按钮（底部为“送出点亮粉丝团”送礼按钮），按用户要求不走礼物按钮，跳过')
            close_fn()
            return 'skip'
        if self.handle_fanclub_join_click(target[0], target[1]):
            return 'done'
        close_fn()
        return 'skip'

    def dismiss_blocking_live_overlays(self, allow_result_close=True):
        """主循环每轮优先清理遮挡层：开奖结果弹窗（无 pending 时）和“开启小窗”系统提示。"""
        try:
            if allow_result_close:
                res = self.read_draw_result()
                if res:
                    print('主循环检测到未关闭的开奖结果弹窗，优先点击圆形X安全关闭，不切房不扫描')
                    ox, oy = profile_value(self, 'overlay_result_x_point')
                    hit = self.locate_close_button((ox, oy), context='overlay_result_x')
                    if hit:
                        ox, oy = hit['x'], hit['y']
                    self.safe_click_point(ox, oy, action='close_result', context='overlay_result_x')
                    self.operation.wait(2)
                    if self.read_draw_result():
                        okx, oky = profile_value(self, 'overlay_result_ok_point')
                        hit = self.locate_close_button((okx, oky), context='overlay_result_ok')
                        if hit:
                            okx, oky = hit['x'], hit['y']
                        self.safe_click_point(okx, oky, action='close_result', context='overlay_result_ok')
                        self.operation.wait(2)
                    return True
            self.operation.capture_screen(self.device_id)
            px1, py1, px2, py2 = profile_value(self, 'pip_prompt_crop')
            self.operation.crop_region((px1, py1), (px2, py2), '', 'pip_prompt_check')
            pip_text = self.operation.ocr_region('pip_prompt_check', 0) or ''
            if '开启小窗' in pip_text and ('暂时不用' in pip_text or '取消' in pip_text):
                px, py = profile_value(self, 'pip_cancel_fallback_point')
                try:
                    boxes = self.find_ocr_text_boxes(profile_value(self, 'pip_prompt_crop'), 'pip_prompt_btn', 0)
                    hit = next((b for b in boxes if '暂时不用' in b['text'] or '取消' in b['text']), None)
                    if hit:
                        px, py = (int(hit['cx']), int(hit['cy']))
                except Exception:
                    pass
                print(f'检测到“开启小窗”提示遮挡，点击“暂时不用”（{px}, {py}）保持当前直播间')
                self.safe_click_point(px, py, action='general', context='pip_prompt_cancel')
                self.operation.wait(2)
                return True
        except Exception as exc:
            print('清理遮挡弹窗异常（忽略）：%r' % exc)
        return False

    def read_draw_result(self):
        """判定福袋抽奖的结果"""
        self._last_result_title_text = ''
        self.operation.capture_screen(self.device_id)
        _c = self.profile.get('draw_title_crop', (140, 420, 940, 545))
        self.operation.crop_region(_c[:2], _c[2:], '', 'lucky_draw_title')
        title_text = self.operation.ocr_region('lucky_draw_title')
        if '未中奖' in title_text or '没有抽中' in title_text or '未抽中' in title_text or ('没抽中' in title_text):
            print(f'开奖结果大标题：{title_text}')
            self._last_result_title_text = title_text
            return 'new_no_award'
        _c = self.profile.get('draw_tuangou_title_crop', (140, 850, 940, 980))
        self.operation.crop_region(_c[:2], _c[2:], '', 'lucky_draw_tuangou_title')
        tg_title = self.operation.ocr_region('lucky_draw_tuangou_title')
        if '恭喜抽中福袋' in tg_title or '恭喜抽中' in tg_title:
            print(f'团购福袋中奖弹窗标题：{tg_title}')
            self._last_result_title_text = tg_title
            return 'tuangou_win'
        if getattr(self, 'super_fudai', False):
            _c = self.profile.get('draw_result_body_crop_super', (140, 420, 940, 720))
            self.operation.crop_region(_c[:2], _c[2:], '', 'lucky_draw_result')
        else:
            _c = self.profile.get('draw_result_body_crop_normal', (200, 540, 880, 720))
            self.operation.crop_region(_c[:2], _c[2:], '', 'lucky_draw_result')
        lucky_draw_result = self.operation.ocr_region('lucky_draw_result')
        print(f'开奖结果弹窗文字：{lucky_draw_result}')
        self._last_result_ocr_text = lucky_draw_result
        if '恭喜获得' in lucky_draw_result or '恭喜中奖' in lucky_draw_result:
            self._last_result_title_text = lucky_draw_result
            return 'win_dialog'
        if any((k in lucky_draw_result for k in ('没有抽中', '未中奖', '未抽中', '没抽中'))):
            self._last_result_title_text = lucky_draw_result
            return 1
        if getattr(self, '_wide_result_scan_enabled', True):
            return self._scan_lucky_draw_result_wide()
        return False

    def _scan_lucky_draw_result_wide(self):
        """宽区锚点兜底：固定小裁剪都没读出结果（弹窗位置/大小改版）时，扫中心弹窗大区按关键词文字框判定。

        复用 safe_click_scan_crop (0,260,1080,1700)；只认水平居中区域（150<=cx<=930）里的文字框，
        避免背景视频贴纸/公屏小字误报；任何异常按 False 处理（不影响旧路径）。
        调用方（poll_pending）在开奖前 25 秒窗口内会通过 _wide_result_scan_enabled=False 关闭兜底，
        避免把直播画面里的旧开奖文字当成本次结果，也省掉开奖前每轮额外的大区 OCR。
        """
        try:
            boxes = self.find_ocr_text_boxes(self.profile.get('safe_click_scan_crop', (0, 260, 1080, 1700)), 'lucky_draw_wide', 0)
        except Exception as exc:
            print('宽区开奖结果兜底扫描异常（忽略）：%r' % exc)
            return False
        screen_w = int(self.profile.get('resolution', (1080, 2160))[0]) if isinstance(getattr(self, 'profile', None), dict) else 1080
        min_cx, max_cx = screen_w * 150.0 / 1080.0, screen_w * 930.0 / 1080.0
        center_texts = [str(b.get('text') or '') for b in (boxes or []) if min_cx <= float(b.get('cx', 0) or 0) <= max_cx]
        text = ''.join(center_texts)
        if not text:
            return False
        if any((k in text for k in ('没有抽中', '未中奖', '未抽中', '没抽中'))):
            print(f'宽区兜底识别到未中奖：{text[:80]}')
            self._last_result_title_text = text
            return 'new_no_award'
        if '恭喜抽中福袋' in text or '恭喜抽中' in text:
            print(f'宽区兜底识别到团购中奖标题：{text[:80]}')
            self._last_result_title_text = text
            return 'tuangou_win'
        if '恭喜获得' in text or '恭喜中奖' in text:
            print(f'宽区兜底识别到中奖弹窗：{text[:80]}')
            self._last_result_title_text = text
            self._last_result_ocr_text = text
            return 'win_dialog'
        return False

    def is_checkout_page(self):
        """检测当前是否停留在下单/支付成功页面；测试模式只做识别，绝不保留支付流程。"""
        self.operation.capture_screen(self.device_id)
        confirm_box = profile_value(self, 'order_confirm_crop')
        self.operation.crop_region(tuple(confirm_box[:2]), tuple(confirm_box[2:]), '', 'order_confirm')
        text = self.operation.ocr_region('order_confirm')
        if '购买成功' in text:
            print('检测到下单成功页（测试模式将立即返回）')
            return True
        return False

    def close_reward_dialog(self, reward_y=0):
        """测试模式下的中奖处理：只保留证据截图并关闭弹窗，不勾选协议、不点领取、不下单、不提现。"""
        print('【测试模式】中奖后只保存截图并关闭弹窗：不勾选协议、不点领取、不下单、不提现')
        self._popup_delay()
        self.operation.archive_screen_snapshot(self.device_id)
        if reward_y:
            close_x = 540 * self.resolution_ratio_x // 1080
            close_y = (reward_y + 180) * self.resolution_ratio_y // 2400
            self.safe_click_point(close_x, close_y, action='close_result', context='legacy_win_close')
            print('点击旧版中奖弹窗关闭位置')
        else:
            self.operation.press_back(self.device_id)
            print('按返回键关闭中奖弹窗')
        self.operation.wait(2)
        if self.is_checkout_page():
            print('异常：检测到下单成功页，立即按返回（测试模式绝不保留支付流程）')
            self.operation.press_back(self.device_id)
            self.operation.wait(2)

    def sleep_interruptible(self, seconds, reason=''):
        """分段睡眠：期间保持桌面心跳，可被夜间/停止逻辑感知（不阻塞状态发布）。"""
        remaining = max(0.0, float(seconds or 0))
        while remaining > 0:
            chunk = min(10.0, remaining)
            time.sleep(chunk)
            remaining -= chunk
            self.publish_ui(force=False)
        return True

    def in_night_time(self, hour=None):
        """当前是否处于夜间停跑区间（读取 risk_control.night_sleep）。"""
        night = self._risk('night_sleep', {'enabled': True, 'start_hour': 1, 'end_hour': 7})
        if not isinstance(night, dict) or not night.get('enabled', True):
            return False
        try:
            start = int(night.get('start_hour', 1))
            end = int(night.get('end_hour', 7))
        except Exception:
            return False
        try:
            h = int(self.operation.current_hour()) if hour is None else int(hour)
        except Exception:
            return False
        if start < end:
            return start <= h < end
        return h >= start or h < end

    def check_battery_level(self):
        """低电量保护：电量低于 30% 且未充电时暂停操作并提示充电；按 battery_check_interval_sec 限流，读取失败不阻塞。"""
        now = time.time()
        interval = float(self._risk('battery_check_interval_sec', 60))
        last = float(getattr(self, '_last_battery_check', 0.0) or 0.0)
        if now - last < interval:
            return
        self._last_battery_check = now
        level, charging = self.operation.get_battery_info(self.device_id)
        if level < 0:
            return
        while level < 30 and not charging:
            if self.in_night_time():
                return
            print(f'设备电量较低（{level}%），暂停操作等待充电后继续挂机')
            self._last_ui_error = f'手机电量 {level}%，暂停操作，请充电'
            self.publish_ui(run_status='low_battery', force=True)
            self.sleep_interruptible(1800, '低电量暂停')
            level, charging = self.operation.get_battery_info(self.device_id)
            if level < 0:
                break
        if self._last_ui_error.startswith('手机电量'):
            self._last_ui_error = ''
        self.publish_ui(run_status='running', force=True)

    def _handle_device_lost(self):
        """ADB 设备掉线：发布 device_lost 状态并退避重连，直到设备回来或进入夜间停跑。
        返回 True 表示设备已恢复；False 表示进入夜间停跑（交回主循环处理）。"""
        self._last_ui_error = 'ADB 设备连接丢失，等待重连'
        self.publish_ui(run_status='device_lost', force=True)
        print('检测到 ADB 设备连接丢失，进入退避重连（不操作手机、不重启抖音）')
        try:
            self.bump_stat('device_lost')
        except Exception:
            pass
        interval = self._risk_pos('device_retry_interval_sec', 30)
        while True:
            if self.in_night_time():
                return False
            try:
                self.operation.adb_reconnect(self.device_id)
            except Exception:
                pass
            new_id = None
            try:
                new_id = self.operation.connect_device()
            except Exception as exc:
                print('重新选择设备异常：%r' % exc)
            if new_id and isinstance(new_id, str):
                if new_id != self.device_id:
                    print(f'设备已切换：{self.device_id} -> {new_id}')
                    self.device_id = new_id
                    try:
                        self.apply_screen_metrics(self.operation.screen_metrics(self.device_id))
                    except Exception as exc:
                        print('新设备屏幕参数读取失败：%r' % exc)
                self._last_ui_error = ''
                print('ADB 设备已重新连接，恢复运行')
                self.publish_ui(run_status='running', force=True)
                return True
            print(f'仍未检测到 ADB 设备，{int(interval)} 秒后重试')
            self.sleep_interruptible(interval, '等待设备重连')

    def run_loop(self, device_id='', needswitch=False, wait_minutes=15):
        """福袋抽奖主逻辑：风控行为 + 参与策略 + 多槽位/待开奖调度 + 启动与异常恢复"""
        pending_draws = self.restore_pending_draws()
        sched = FudaiScheduler(self)
        self._scheduler = sched
        self._active_pending_list = pending_draws
        stats = sched.initialize(device_id)
        self.publish_ui(run_status='starting', force=True)
        state = {'session_start': time.time(), 'session_limit': self._rand_range('session_minutes', [120, 240]) * 60, 'no_fudai_since': time.time(), 'next_switch_wait': self._rand_range('switch_room_after_no_fudai_min', [0.8, 1.2]) * 60, 'last_like_ts': 0, 'last_screen_check': 0, 'avatar_sig': None, 'avatar_change_votes': 0, 'first_uncertain_ts': 0, 'guard_failures': 0}
        sched.stats = stats
        sched.state = state
        if sched.handle_night_time(self.operation.current_hour(), stats, state):
            state['session_start'] = time.time()
            state['session_limit'] = self._rand_range('session_minutes', [120, 240]) * 60
        try:
            self.normalize_startup()
        except Exception as e:
            print(f'启动归一化异常（继续进入主循环重试）：{e}')
            try:
                self.save_fail_snapshot('startup_normalize')
                self.operation.wait(5)
            except Exception:
                pass
        print('风控配置概览：enabled={}，普通={}，超级={}，团购={}，每日上限={}，跳过率={}，夜间停跑={}，每日花钻上限={}'.format(self.risk_config.get('enabled', True), self.risk_config.get('normal_fudai', True), self.risk_config.get('super_fudai', True), self.risk_config.get('tuangou_fudai', False), self.risk_config.get('daily_join_limit', 20), self.risk_config.get('skip_rate', 0.15), self.risk_config.get('night_sleep', {}).get('enabled', True), self.risk_config.get('fanclub_daily_coin_limit', 20)))
        print(f"今日已参与次数：{self.runtime_state.get('daily_join_count', 0)}/{self.risk_config.get('daily_join_limit', 20)}；今日粉丝团花钻：{self.runtime_state.get('fanclub_coin_spent', 0)}/{self.risk_config.get('fanclub_daily_coin_limit', 20)}")
        while True:
            try:
                self.publish_ui(run_status='running', force=False)
                self.check_battery_level()
                current_hour = self.operation.current_hour()
                if sched.handle_night_time(current_hour, stats, state):
                    state['session_start'] = time.time()
                    state['session_limit'] = self._rand_range('session_minutes', [120, 240]) * 60
                    continue
                now = time.time()
                if self.risk_config.get('session_rest_enabled', False) and (not pending_draws) and (now - state['session_start'] >= state['session_limit']):
                    rest_sec = self._rand_range('rest_minutes', [30, 90]) * 60
                    print(f"本次 session 已运行约 {(now - state['session_start']) / 60:.1f} 分钟，完全暂停操作并休息 {rest_sec / 60:.1f} 分钟，不参与福袋")
                    self.publish_ui(run_status='resting', force=True)
                    rest_left = rest_sec
                    while rest_left > 0:
                        chunk = min(10, rest_left)
                        time.sleep(chunk)
                        rest_left -= chunk
                        self.publish_ui(run_status='resting', force=True)
                    self.publish_ui(run_status='running', force=True)
                    state['session_start'] = time.time()
                    state['session_limit'] = self._rand_range('session_minutes', [120, 240]) * 60
                    state['next_switch_wait'] = self._rand_range('switch_room_after_no_fudai_min', [0.8, 1.2]) * 60
                    state['no_fudai_since'] = time.time()
                    stats['swipe_times'] = 0
                    self.bump_stat('session_rests')
                    continue
                guard_interval = float(self._risk('screen_check_interval_sec', 60))
                if now - state.get('last_screen_check', 0) >= guard_interval:
                    state['last_screen_check'] = time.time()
                    print('定时守护检查（亮屏/前台/直播间/电量）')
                    if self.ensure_phone_ready():
                        state['guard_failures'] = 0
                    else:
                        state['guard_failures'] = int(state.get('guard_failures', 0)) + 1
                        if state['guard_failures'] >= 2:
                            state['last_screen_check'] = 0
                            if self._handle_device_lost():
                                state['guard_failures'] = 0
                                try:
                                    self.normalize_startup()
                                except Exception as exc:
                                    print(f'设备恢复后启动归一化异常（忽略）：{exc!r}')
                            continue
                if self.dismiss_blocking_live_overlays(allow_result_close=not bool(pending_draws)):
                    continue
                if pending_draws:
                    sched.poll_pending(pending_draws, stats, state, current_hour)
                    continue
                if self.detect_external_room_change(state):
                    continue
                rs_main = self._get_room_stats()
                max_sw = int(self._risk('max_room_switches_per_session', 0))
                leave_room, leave_reason = should_leave_room(0, rs_main.get('joins', 0), time.time() - float(rs_main.get('enter_ts', time.time()) or time.time()), self._risk('max_joins_per_room', 2), self._risk('room_max_dwell_min', 15), time.time() - state['no_fudai_since'], state['next_switch_wait'], max_sw, stats.get('swipe_times', 0))
                if leave_room:
                    sched.try_switch_room(stats, state, current_hour, leave_reason)
                    continue
                self.set_action('巡检当前房间寻找福袋中')
                x = self.locate_bag_entry()
                if x:
                    self.purge_fudai_ignore()
                    res = sched.process_candidate(x, stats, current_hour)
                    print(f'候选处理结果：{res}')
                    continue
                stats['wait_times'] = stats.get('wait_times', 0) + 1
                if self.check_dangerous_popup_and_dismiss():
                    continue
                if not self.check_in_live_room():
                    if self.read_draw_result():
                        print('检测到残留福袋结果弹窗遮挡，仅点击弹窗外关闭位置，不退出直播间')
                        self.safe_click_point(*profile_value(self, 'no_award_x_close_point'), action='close_result', context='stray_result_close')
                        self.operation.wait(2)
                        continue
                    print('检测到当前不在直播间画面（可能误入商城/商品页），尝试返回直播间')
                    self.recover_to_live_room()
                    continue
                if self.live_ended():
                    print('当前直播间已结束，恢复直播间')
                    self.recover_to_live_room()
                    continue
                self.do_random_like_if_needed(state)
                elapsed = time.time() - state['no_fudai_since']
                threshold = state['next_switch_wait']
                sleep_sec = min(15.0, max(1.0, threshold - (time.time() - state['no_fudai_since'])))
                print(f'直播间暂无福袋：已连续 {int(elapsed)} 秒，达到 {int(threshold)} 秒切房；本次分段等待 {int(sleep_sec)} 秒')
                waited = 0.0
                while waited < sleep_sec:
                    chunk = min(10.0, sleep_sec - waited)
                    time.sleep(chunk)
                    waited += chunk
                    self.publish_ui(run_status='running', force=False)
                continue
            except Exception as e:
                self._last_ui_error = repr(e)
                self.publish_ui(run_status='error', force=True)
                print(f'主循环异常（已捕获，将保存现场并尝试恢复）：{e}')
                try:
                    import traceback
                    traceback.print_exc()
                    self.save_fail_snapshot('main_loop_exception')
                    self.bump_stat('errors_recovered')
                except Exception:
                    pass
                try:
                    time.sleep(8)
                    ok_recover = self.ensure_phone_ready()
                except Exception as e2:
                    print(f'异常恢复失败，等待10秒后重试：{e2}')
                    ok_recover = False
                    time.sleep(10)
                if not ok_recover:
                    state['guard_failures'] = int(state.get('guard_failures', 0)) + 1
                    if state['guard_failures'] >= 2:
                        if self._handle_device_lost():
                            state['guard_failures'] = 0
                            try:
                                self.normalize_startup()
                            except Exception as exc:
                                print(f'设备恢复后启动归一化异常（忽略）：{exc!r}')
                        else:
                            state['guard_failures'] = 0
if __name__ == '__main__':
    print('本文件是主程序模块，请通过 启动测试版.bat 或 douyin_guaji.py 启动。')
    sys.exit(0)
