# -*- coding: utf-8 -*-
"""FudaiScheduler 独立类直接单元测试（原闭包拆成独立类后可直接单测，锁住真机踩过的回归坑）。"""
import os
import sys
import tempfile
import time
from unittest import mock
import numpy as np

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from runtime_store import DrawStateStore
from fudai_scheduler import FudaiScheduler


def make_app(tmpdir):
    app = mock.Mock()
    app.draw_store = DrawStateStore(tmpdir)
    app.draw_store.history = []
    app.risk_config = {
        'max_joins_per_room': 2, 'room_max_dwell_min': 15, 'draw_poll_before_sec': 25,
        'draw_poll_after_sec': 30, 'switch_room_after_no_fudai_min': [1, 1],
        'skip_conditions': [], 'skip_rate': 0.0, 'enabled': False,
    }
    app._risk = lambda k, d=None: app.risk_config.get(k, d)
    app._rand_range = lambda k, d: float(d[0])
    app._get_room_stats = mock.Mock(return_value={'enter_ts': time.time(), 'joins': 0})
    app.operation.wait = mock.Mock()
    app.operation.capture_screen = mock.Mock(return_value=True)
    return app


def base_pending(draw_ts, prize='总100钻石'):
    return {
        'draw_id': 'pid-' + str(int(draw_ts)), 'room_key': 'name:主播A', 'room_name': '主播A',
        'slot': 0, 'x': 82, 'type': 'normal', 'prize': prize, 'draw_ts': draw_ts,
        'participation_status': 'joined',
    }


def main():
    failures = []

    def check(name, cond, detail=''):
        print(('OK   ' if cond else 'FAIL ') + name + ((' | ' + str(detail)) if detail and not cond else ''))
        if not cond:
            failures.append(name)

    # 1) 首次已识别未中奖、复核时弹窗消失 → 采信首次结果结算 no_award、沿用首次截图、不盲点关闭
    with tempfile.TemporaryDirectory() as tmp:
        app = make_app(tmp)
        p = base_pending(time.time() - 5)
        app.draw_store.add_or_update(dict(p))
        sched = FudaiScheduler(app)
        app.read_draw_result = mock.Mock(return_value=False)  # 复核这一次弹窗已消失
        app._last_result_title_text = '未中奖，好运在路上'
        app.save_result_screenshot = mock.Mock(return_value='D:/fake/first_shot.png')
        app.safe_click_point = mock.Mock(return_value=True)
        app.complete_pending = lambda item, st, ev, shot, obs: (
            app.draw_store.complete_matching(item, st, ev, shot, obs))

        ok1 = sched.apply_draw_result('new_no_award', app.draw_store.pending[0], {})
        h = app.draw_store.history[-1]
        check('首次未中奖复核弹窗消失→仍按 no_award 结算（不再记 unknown）',
              ok1 is True and len(app.draw_store.pending) == 0 and h['result_status'] == 'no_award')
        check('弹窗已消失时不盲点关闭坐标且凭证用首次截图',
              app.safe_click_point.call_count == 0 and h['screenshot'] == 'D:/fake/first_shot.png', h)

    # 2) 首次中奖但复核消失 → 保守不结算中奖，保留 pending
    with tempfile.TemporaryDirectory() as tmp:
        app = make_app(tmp)
        p = base_pending(time.time() - 5)
        app.draw_store.add_or_update(dict(p))
        app.read_draw_result = mock.Mock(return_value=False)
        app._last_result_title_text = '恭喜中奖'
        app.save_result_screenshot = mock.Mock(return_value='D:/fake/win_first.png')
        app.complete_pending = lambda item, st, ev, shot, obs: app.draw_store.complete_matching(item, st, ev, shot, obs)
        sched = FudaiScheduler(app)
        ok2 = sched.apply_draw_result('win_dialog', app.draw_store.pending[0], {})
        check('首次中奖但复核消失→保守不记中奖（保留 pending 继续观察）',
              ok2 is False and len(app.draw_store.pending) == 1)

    # 2b) 结算后弹窗仍未关闭 → 登记滞留标记；下一次 poll_pending 只安全关闭，不把旧弹窗结算给下一条待开奖
    with tempfile.TemporaryDirectory() as tmp:
        app = make_app(tmp)
        p = base_pending(time.time() - 5)
        app.draw_store.add_or_update(dict(p))
        sched = FudaiScheduler(app)
        app.read_draw_result = mock.Mock(return_value='new_no_award')
        app._last_result_title_text = '未中奖，好运在路上'
        app.save_result_screenshot = mock.Mock(return_value='D:/fake/x.png')
        app.safe_click_point = mock.Mock(return_value=False)
        app.save_fail_snapshot = mock.Mock()
        app.complete_pending = lambda item, st, ev, shot, obs: app.draw_store.complete_matching(item, st, ev, shot, obs)
        sched.apply_draw_result('new_no_award', app.draw_store.pending[0], {})
        m = app._unclosed_result
        check('结算后弹窗仍未关闭→登记滞留标记（kind=new_no_award）',
              isinstance(m, dict) and m.get('kind') == 'new_no_award' and m.get('ftype') == 'normal'
              and len(app.draw_store.pending) == 0, m)

    with tempfile.TemporaryDirectory() as tmp:
        app = make_app(tmp)
        now = time.time()
        p = base_pending(now + 20)
        app.draw_store.add_or_update(dict(p))
        sched = FudaiScheduler(app)
        app._unclosed_result = {'ts': now, 'kind': 'new_no_award', 'ftype': 'normal'}
        app.read_draw_result = mock.Mock(side_effect=['new_no_award', False])
        app.safe_click_point = mock.Mock(return_value=True)
        app.complete_pending = mock.Mock()
        app.classify_room_match = mock.Mock(return_value='match')
        sched.poll_pending(app.draw_store.pending, {'swipe_times': 0}, {'no_fudai_since': now}, 12)
        check('滞留结果弹窗优先安全关闭，不把旧弹窗结算给窗口内的下一条待开奖',
              app.safe_click_point.call_count == 1 and app.complete_pending.call_count == 0
              and len(app.draw_store.pending) == 1 and app._unclosed_result is None,
              (app.safe_click_point.call_args, app.complete_pending.call_count, app._unclosed_result))

    # 2c) 坐标收口：关闭点必须来自 profile（假 profile 坐标生效，说明不是写死字面量）
    with tempfile.TemporaryDirectory() as tmp:
        app = make_app(tmp)
        now = time.time()
        app.profile = {'super_no_award_ok_point': (111, 222), 'no_award_x_close_point': (333, 444),
                       'tuangou_win_close_point': (555, 666), 'super_win_close_point': (777, 888),
                       'normal_win_close_point': (999, 1010), 'icon_tap_y': 321,
                       'room_switch_swipe': (11, 22, 33, 44)}
        app.draw_store.add_or_update(dict(base_pending(now - 5)))
        app.read_draw_result = mock.Mock(return_value='new_no_award')
        app._last_result_title_text = '未中奖'
        app.save_result_screenshot = mock.Mock(return_value='D:/fake/z.png')
        app.safe_click_point = mock.Mock(return_value=True)
        app.save_fail_snapshot = mock.Mock()
        app.complete_pending = lambda item, st, ev, shot, obs: app.draw_store.complete_matching(item, st, ev, shot, obs)
        sched = FudaiScheduler(app)
        sched.apply_draw_result('new_no_award', app.draw_store.pending[0], {})
        first_click = app.safe_click_point.call_args_list[0]
        check('未中奖关闭点来自 profile（假 profile 111,222 生效，不是写死的 540,1234）',
              tuple(first_click.args[:2]) == (111, 222), first_click.args)

    with tempfile.TemporaryDirectory() as tmp:
        app = make_app(tmp)
        now = time.time()
        app.profile = {'tuangou_win_close_point': (555, 666), 'normal_win_close_point': (999, 1010),
                       'super_win_close_point': (777, 888)}
        app.draw_store.add_or_update(dict(base_pending(now + 60)))
        sched = FudaiScheduler(app)
        app._unclosed_result = {'ts': now, 'kind': 'tuangou_win', 'ftype': 'normal'}
        app.read_draw_result = mock.Mock(side_effect=['tuangou_win', False])
        app.safe_click_point = mock.Mock(return_value=True)
        sched.poll_pending(app.draw_store.pending, {'swipe_times': 0}, {'no_fudai_since': now}, 12)
        stale_click = app.safe_click_point.call_args_list[0]
        check('滞留弹窗关闭点来自 profile（假 profile 555,666 生效）',
              tuple(stale_click.args[:2]) == (555, 666), stale_click.args)

    # 3) poll_pending 非窗口等待期、距开奖不足45秒时不调用 process_candidate 开新福袋
    with tempfile.TemporaryDirectory() as tmp:
        app = make_app(tmp)
        now = time.time()
        p = base_pending(now + 30)
        app.draw_store.add_or_update(dict(p))
        sched = FudaiScheduler(app)
        stats, state = {'swipe_times': 0}, {'no_fudai_since': now}
        app.classify_room_match = mock.Mock(return_value='match')
        app.check_in_live_room = mock.Mock(return_value=True)
        app.do_random_like_if_needed = mock.Mock()
        app.purge_fudai_ignore = mock.Mock()
        app._get_fudai_candidates_by_ocr = mock.Mock(return_value=[{'tap_x': 200, 'x': 200, 'slot': 1, 'kind': 'countdown'}])
        app.is_candidate_ignored = mock.Mock(return_value=False)
        app.calibrate_pending_draw = mock.Mock()
        app.can_join_today = mock.Mock(return_value=True)
        app.refresh_room_identity = mock.Mock()
        with mock.patch.object(sched, 'process_candidate') as pc_mock:
            sched.poll_pending(sched.pending, stats, state, 0)
        check('距开奖 30 秒（窗口外但<45秒）→ 不点开其他槽位新福袋评估', pc_mock.call_count == 0)

    # 4) confirm_can_switch_before_swipe 在 pending 已清空但同房配额满时直接放行，不开新候选
    with tempfile.TemporaryDirectory() as tmp:
        app = make_app(tmp)
        app._get_room_stats = mock.Mock(return_value={'enter_ts': time.time(), 'joins': 2})
        sched = FudaiScheduler(app)
        stats, state = {'swipe_times': 0}, {}
        with mock.patch.object(sched, 'process_candidate') as pc_mock:
            allow = sched.confirm_can_switch_before_swipe(stats, state, 12)
        check('同房抽满配额且 pending 为空→切房复核直接放行不开新福袋', allow is True and pc_mock.call_count == 0)


    # 5) 回归：process_candidate 已参与分支曾引用闭包变量 state 导致 NameError
    def _prep_candidate_app(tmp, btn_text, meta_kind):
        app = make_app(tmp)
        app.device_id = 'offline'
        app.current_room = {'key': 'name:主播A', 'name': '主播A'}
        app.get_candidate_meta = mock.Mock(return_value={'kind': meta_kind, 'seconds': 120, 'tap_x': 82, 'tap_y': 335})
        app.slot_from_x = mock.Mock(return_value=0)
        app.refresh_room_identity = mock.Mock()
        app.should_random_skip = mock.Mock(return_value=False)
        app.bump_stat = mock.Mock()
        app.ignore_fudai_x = mock.Mock()
        app.register_pending = mock.Mock(return_value={'room_name': '主播A', 'prize': '总100钻石'})
        app.close_any_fudai_dialog = mock.Mock()
        app.close_panel_outside = mock.Mock()
        app.display_prize = lambda raw, ft: raw
        app.can_join_today = mock.Mock(return_value=True)
        app.operation.tap = mock.Mock()
        app.operation.wait = mock.Mock()
        app.operation.parse_countdown = mock.Mock(return_value=(120, time.time() + 120))
        app.operation.capture_screen = mock.Mock(return_value=True)
        panel = {'kind': 'normal', 'is_panel': True, 'time_text': '02:00', 'full_text': '福袋 倒计时 参与条件',
                 'content_text': '发送评论：测试', 'prize_raw': '总100钻石', 'prize_class': 'diamond',
                 'joined_count': 3, 'prize_count': 10, 'total_diamonds': 100, 'per_unit_diamond': 10.0,
                 'btn_text': btn_text, 'tasks_text': '', 'expected_comment': '测试'}
        app.parse_open_fudai_panel = mock.Mock(return_value=panel)
        return app

    with tempfile.TemporaryDirectory() as tmp:
        app = _prep_candidate_app(tmp, '已参与', 'pending')
        sched = FudaiScheduler(app)
        sched.state = {'no_fudai_since': 0}
        res = sched.process_candidate(82, {'swipe_times': 0}, 12)
        check('process_candidate 已参与登记分支不再 NameError 且更新 state 计时',
              res == 'joined' and sched.state['no_fudai_since'] > 0 and app.register_pending.called)

    with tempfile.TemporaryDirectory() as tmp:
        app = _prep_candidate_app(tmp, '去发表评论', 'countdown')
        app.evaluate_prize_policy = lambda info, ftype, ls: ('ok', 'ok', 'pass')
        app.required_min_remaining = lambda ft, ct='': 0
        app.save_action_screenshot = mock.Mock(return_value='')
        app.join_bag = mock.Mock(return_value=True)
        app._attend_status = 'joined'
        app._attend_already_participated = False
        app._participation_evidence = '评论上屏'
        app._expected_comment = '测试'
        app.inc_daily_join = mock.Mock()
        app._risk = lambda k, d=None: (48.0 if k == 'room_max_dwell_min' else app.risk_config.get(k, d))
        app.risk_config['max_countdown_sec'] = 1800
        sched = FudaiScheduler(app)
        sched.state = {'no_fudai_since': 0, 'next_switch_wait': 999}
        res2 = sched.process_candidate(82, {'swipe_times': 0}, 12)
        check('process_candidate 新参与登记分支不再 NameError 且更新切房计时',
              res2 == 'joined' and sched.state['no_fudai_since'] > 0 and sched.state['next_switch_wait'] == 48.0)
        check('倒计时解析把 max_countdown_sec 传给 parse_countdown（配置 1800 生效）',
              app.operation.parse_countdown.call_args.kwargs.get('max_seconds') == 1800,
              app.operation.parse_countdown.call_args)

    # 6) P2-1：potential_history=True 只是“可能是历史待开奖”，确认是新福袋后必须补回同房配额检查
    with tempfile.TemporaryDirectory() as tmp:
        app = _prep_candidate_app(tmp, '去发表评论', 'countdown')
        now = time.time()
        app.current_room = {'key': 'name:主播A', 'name': '主播A'}
        app.draw_store.add_or_update({'room_key': 'name:主播A', 'room_name': '主播A', 'slot': 0, 'x': 82, 'type': 'normal', 'prize': '另一个奖品', 'draw_ts': now + 120, 'participation_status': 'joined'})
        app._get_room_stats = mock.Mock(return_value={'enter_ts': now, 'joins': 2})
        app.join_bag = mock.Mock(return_value=True)
        sched = FudaiScheduler(app)
        sched.state = {'no_fudai_since': 0, 'next_switch_wait': 999}
        res_q = sched.process_candidate(82, {'swipe_times': 0}, 12)
        check('P2-1：potential_history 候选核对后是新福袋且同房配额已满→重新拦截，不再绕过配额参与',
              res_q == 'room_quota' and not app.join_bag.called and app.close_panel_outside.called,
              (res_q, app.join_bag.called, app.close_panel_outside.called))

    with tempfile.TemporaryDirectory() as tmp:
        app = _prep_candidate_app(tmp, '去发表评论', 'countdown')
        now = time.time()
        app.current_room = {'key': 'name:主播A', 'name': '主播A'}
        app.draw_store.add_or_update({'room_key': 'name:主播A', 'room_name': '主播A', 'slot': 0, 'x': 82, 'type': 'normal', 'prize': '总100钻石', 'draw_ts': now + 120, 'participation_status': 'joined'})
        app._get_room_stats = mock.Mock(return_value={'enter_ts': now, 'joins': 2})
        app.verify_participation = mock.Mock(return_value='joined')
        app._participation_evidence = '已有参与记录'
        app.is_fudai_panel_open = mock.Mock(return_value=False)
        app.publish_ui = mock.Mock()
        app.join_bag = mock.Mock(return_value=True)
        sched = FudaiScheduler(app)
        sched.state = {'no_fudai_since': 0, 'next_switch_wait': 999}
        res_h = sched.process_candidate(82, {'swipe_times': 0}, 12)
        check('P2-1 回归：potential_history 命中已有待开奖时仍可核验（同房配额满不误拦历史记录）',
              res_h == 'joined' and app.verify_participation.called and not app.join_bag.called,
              (res_h, app.verify_participation.called, app.join_bag.called))

    # 7) P2-2：混型开奖窗口按类型依次探测，正文裁剪不再被 window_items[0] 的类型带偏
    with tempfile.TemporaryDirectory() as tmp:
        app = make_app(tmp)
        now = time.time()
        app.draw_store.add_or_update({'draw_id': 'id-norm', 'room_key': 'name:主播A', 'room_name': '主播A', 'slot': 0, 'x': 82, 'type': 'normal', 'prize': '奖品A', 'draw_ts': now - 2, 'participation_status': 'joined'})
        app.draw_store.add_or_update({'draw_id': 'id-super', 'room_key': 'name:主播A', 'room_name': '主播A', 'slot': 1, 'x': 160, 'type': 'super', 'prize': '奖品B', 'draw_ts': now + 3, 'participation_status': 'joined'})
        sched = FudaiScheduler(app)
        seen_flags = []

        def _fake_check_mixed():
            seen_flags.append((app.super_fudai, app.tuangou_fudai))
            return False if len(seen_flags) == 1 else 'win_dialog'

        app.read_draw_result = mock.Mock(side_effect=_fake_check_mixed)
        app.classify_room_match = mock.Mock(return_value='match')
        sched.apply_draw_result = mock.Mock(return_value=True)
        sched.poll_pending(app.draw_store.pending, {'swipe_times': 0}, {}, 12)
        tgt = sched.apply_draw_result.call_args.args[1] if sched.apply_draw_result.called else {}
        check('P2-2：混型窗口先按 normal 探测失败后改用 super 裁剪再探测（super_fudai 依次 False→True）',
              seen_flags == [(False, False), (True, False)], seen_flags)
        check('P2-2：用 super 裁剪识别到 win_dialog 时，结算目标优先取同类型(super)待开奖记录',
              sched.apply_draw_result.call_count == 1 and tgt.get('draw_id') == 'id-super'
              and sched.apply_draw_result.call_args.args[0] == 'win_dialog',
              (sched.apply_draw_result.call_count, tgt.get('draw_id')))

    with tempfile.TemporaryDirectory() as tmp:
        app = make_app(tmp)
        now = time.time()
        app.draw_store.add_or_update({'draw_id': 'only-super', 'room_key': 'name:主播A', 'room_name': '主播A', 'slot': 0, 'x': 82, 'type': 'super', 'prize': '奖品S', 'draw_ts': now - 1, 'participation_status': 'joined'})
        sched = FudaiScheduler(app)
        flags_single = []
        app.read_draw_result = mock.Mock(side_effect=lambda: (flags_single.append(app.super_fudai), 'win_dialog')[1])
        app.classify_room_match = mock.Mock(return_value='match')
        sched.apply_draw_result = mock.Mock(return_value=True)
        sched.poll_pending(app.draw_store.pending, {'swipe_times': 0}, {}, 12)
        check('单类型窗口回归：只探测一次且 super_fudai 正确',
              flags_single == [True] and sched.apply_draw_result.call_count == 1, flags_single)

    # 8) 房间名 OCR 抖动兜底：同奖品/类型/开奖时间 + 头像签名一致 → 命中已有待开奖，不重复登记
    with tempfile.TemporaryDirectory() as tmp:
        app = make_app(tmp)
        now = time.time()
        sig = np.ones((16, 16), dtype=np.float32)
        app.draw_store.add_or_update({
            'room_key': 'name:品牌标C', 'room_name': '品牌标C', 'slot': 1, 'x': 194, 'type': 'super',
            'prize': '保温杯高颜值大容量便携咖啡杯', 'draw_ts': now + 600,
            'participation_status': 'joined', 'avatar_sig': sig.tolist(),
        })
        app.capture_avatar_signature = mock.Mock(return_value=sig.copy())
        sched = FudaiScheduler(app)
        hit = sched._match_pending_by_avatar({'type': 'super', 'prize': '保温杯高颜值大容量便携咖啡杯', 'draw_ts': now + 602})
        app.capture_avatar_signature = mock.Mock(return_value=np.full((16, 16), 200.0, dtype=np.float32))
        miss_avatar = sched._match_pending_by_avatar({'type': 'super', 'prize': '保温杯高颜值大容量便携咖啡杯', 'draw_ts': now + 602})
        check('房间名抖动兜底：奖品/类型/开奖时间一致且头像一致→命中已有待开奖；头像不同→不命中',
              hit is not None and hit.get('room_key') == 'name:品牌标C' and miss_avatar is None,
              (bool(hit), bool(miss_avatar)))

    # 9) 关键按钮 OCR 找框：开奖结果关闭/确认按钮优先用 locate_close_button 的 OCR 结果（仍走 safe_click_point 安全网关）
    with tempfile.TemporaryDirectory() as tmp:
        app = make_app(tmp)
        now = time.time()
        app.draw_store.add_or_update(dict(base_pending(now - 5)))
        sched = FudaiScheduler(app)
        app.read_draw_result = mock.Mock(return_value='new_no_award')
        app._last_result_title_text = '未中奖'
        app.save_result_screenshot = mock.Mock(return_value='D:/fake/ocr_close.png')
        app.safe_click_point = mock.Mock(return_value=True)
        app.save_fail_snapshot = mock.Mock()
        app.complete_pending = lambda item, st, ev, shot, obs: app.draw_store.complete_matching(item, st, ev, shot, obs)
        app.locate_close_button = mock.Mock(return_value={'x': 540, 'y': 1240, 'text': '我知道了'})
        sched.apply_draw_result('new_no_award', app.draw_store.pending[0], {})
        close_call = app.safe_click_point.call_args_list[0]
        check('未中奖确认按钮 OCR 找框命中→点击 OCR 文字框中心 (540,1240) 且仍走 safe_click_point',
              tuple(close_call.args[:2]) == (540, 1240) and close_call.kwargs.get('context') == 'no_award_ok'
              and app.locate_close_button.call_args.kwargs.get('context') == 'no_award_ok',
              (close_call.args, close_call.kwargs))

    with tempfile.TemporaryDirectory() as tmp:
        app = make_app(tmp)
        now = time.time()
        app.profile = {'normal_win_close_point': (999, 1010)}
        app.draw_store.add_or_update(dict(base_pending(now - 5)))
        sched = FudaiScheduler(app)
        app.read_draw_result = mock.Mock(return_value='win_dialog')
        app._last_result_title_text = '恭喜中奖'
        app.save_result_screenshot = mock.Mock(return_value='D:/fake/ocr_close_fb.png')
        app.safe_click_point = mock.Mock(return_value=True)
        app.save_fail_snapshot = mock.Mock()
        app.complete_pending = lambda item, st, ev, shot, obs: app.draw_store.complete_matching(item, st, ev, shot, obs)
        app.locate_close_button = mock.Mock(return_value=None)
        sched.apply_draw_result('win_dialog', app.draw_store.pending[0], {})
        fb_call = app.safe_click_point.call_args_list[0]
        check('关闭按钮 OCR 找框未命中→回退 profile 固定点 (999,1010)',
              tuple(fb_call.args[:2]) == (999, 1010) and fb_call.kwargs.get('context') == 'win_dialog_close',
              (fb_call.args, fb_call.kwargs))

    print('\nRESULT:', 'ALL PASS' if not failures else '%d FAILED: %s' % (len(failures), failures))
    return 1 if failures else 0


if __name__ == '__main__':
    sys.exit(main())
