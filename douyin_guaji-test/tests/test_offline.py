# -*- coding: utf-8 -*-
"""离线回归（项目内，无 ADB / 无真机 / 不写正式状态）。

运行： .venv\\Scripts\\python.exe douyin_guaji-test\\tests\\test_offline.py
覆盖：状态持久化与身份匹配、房间三态判定、开奖弹窗优先与安全点击、倒计时上限、
      粉丝团花钻保护、参与幂等、核验判据、OCR 超时、桌面状态文案等。
"""
import hashlib
import multiprocessing as mp
import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from unittest import mock

import numpy as np

TEST_DIR = str(Path(__file__).resolve().parents[1])
sys.path.insert(0, TEST_DIR)

from runtime_store import DrawStateStore, UiStatePublisher, read_json, same_fudai_identity, room_key_matches, room_key_strong_match, same_fudai_prize_timing
from ocr_worker import RestartableOCR, OcrTimeoutError
from fudai_engine import FudaiEngine, DEVICE_PROFILE
from device_ops import AdbDevice
from desktop_notifier import format_countdown, run_view, layout_text, layout_detail_text

fails = []


def check(name, condition, detail=''):
    print(('OK   ' if condition else 'FAIL ') + name + ((' | ' + str(detail)) if detail else ''))
    if not condition:
        fails.append(name)


def official_hashes():
    result = {}
    for name in ('runtime_state.json', 'draw_state.json', 'ui_state.json'):
        path = os.path.join(TEST_DIR, name)
        if os.path.isfile(path):
            with open(path, 'rb') as f:
                result[name] = hashlib.sha256(f.read()).hexdigest()
    return result


def _silent_worker(conn):
    try:
        conn.recv()
        time.sleep(20)
    except Exception:
        pass


def main():
    before = official_hashes()
    with tempfile.TemporaryDirectory(prefix='douyin-offline-') as data_dir:
        now = time.time()

        # ---------- 1) 持久化与身份 ----------
        store = DrawStateStore(data_dir)
        first = {
            'room_key': 'name:主播甲', 'room_name': '主播甲', 'slot': 1, 'type': 'super',
            'prize': '红米手机', 'draw_ts': now + 300, 'participation_status': 'joined',
        }
        saved = store.add_or_update(first)
        draw_id = saved['draw_id']
        same = store.add_or_update(dict(first))
        check('同一身份去重且保留 draw_id', len(store.pending) == 1 and same['draw_id'] == draw_id)
        store.add_or_update(dict(first, prize='另一个奖品', slot=2))
        check('相同开奖时间不同奖品不合并', len(store.pending) == 2)
        store.add_or_update(dict(first, room_key='name:主播乙', room_name='主播乙'))
        check('相同奖品不同直播间不合并', len(store.pending) == 3)
        reloaded = DrawStateStore(data_dir)
        check('重启恢复待开奖和原开奖时间', len(reloaded.pending) == 3 and
              abs(reloaded.pending[0]['draw_ts'] - first['draw_ts']) < 0.001)

        store.add_or_update(dict(first, draw_id=draw_id, prize='', room_name=''))
        check('空串不覆盖已有奖品/房间名', store.pending[0]['prize'] == '红米手机' and store.pending[0]['room_name'] == '主播甲')
        store.update_participation(draw_id, 'suspected', '一次弱证据')
        check('已确认 joined 不被单次弱证据降级', store.pending[0]['participation_status'] == 'joined')

        # 重复记录结算只认 draw_id
        dup_store = DrawStateStore(os.path.join(data_dir, 'dup-complete'))
        dup_store.pending.append({'draw_id': 'id-A', 'room_key': 'name:甲', 'room_name': '甲', 'slot': 0,
                                  'type': 'normal', 'prize': '总30钻石', 'draw_ts': now + 100,
                                  'participation_status': 'joined'})
        dup_store.pending.append({'draw_id': 'id-B', 'room_key': 'name:甲', 'room_name': '甲', 'slot': 1,
                                  'type': 'normal', 'prize': '总30钻石', 'draw_ts': now + 101,
                                  'participation_status': 'joined'})
        done = dup_store.complete_matching({'draw_id': 'id-B'}, 'no_award', 'test')
        check('重复待开奖结算只认 draw_id 不串单',
              done and done['draw_id'] == 'id-B' and len(dup_store.pending) == 1 and dup_store.pending[0]['draw_id'] == 'id-A')

        api = FudaiEngine.__new__(FudaiEngine)
        api.risk_config = {}
        api.current_room = {'key': 'name:主播乙', 'name': '主播乙'}
        api.capture_avatar_signature = lambda: None
        check('其他房间弹窗不能给旧记录结算', not api.room_matches(first) and api.room_matches({'room_key': 'name:主播乙'}))
        cleaned = api.display_prize('任务抽取奖品60人成功参与／03：12后开奖时尚包包A001', 'super')
        check('奖品清理掉倒计时和人数', cleaned == '时尚包包A001', cleaned)

        # 房间三态判定（新 F：强名称匹配才直接 match；弱包含交给头像签名二次确认）
        pat_room = (np.arange(256).reshape(16, 16).astype(np.float32) % 180) + 10
        api.current_room = {'key': 'name:示例', 'name': '示例'}
        api.capture_avatar_signature = lambda: None
        check('弱包含名称（示例 vs 示例食品旗舰店）且无头像证据→uncertain（不再仅凭名字直接 match）',
              api.classify_room_match({'room_key': 'name:示例食品旗舰店'}) == 'uncertain')
        api.capture_avatar_signature = lambda: pat_room
        check('弱包含名称但头像一致→match（OCR 截断不误伤）',
              api.classify_room_match({'room_key': 'name:示例食品旗舰店', 'avatar_sig': pat_room.tolist()}) == 'match')
        api.current_room = {'key': 'name:示例甄选美丽生活', 'name': '示例甄选美丽生活'}
        api.capture_avatar_signature = lambda: np.full((16, 16), 30.0, dtype=np.float32)
        check('弱包含名称但头像明显不同→mismatch（矩阵号「示例甄选」vs「示例甄选美丽生活」防串房）',
              api.classify_room_match({'room_key': 'name:示例甄选', 'avatar_sig': np.full((16, 16), 200.0, dtype=np.float32).tolist()}) == 'mismatch')
        api.capture_avatar_signature = lambda: pat_room
        check('弱包含名称且头像整体压暗但结构相关→uncertain',
              api.classify_room_match({'room_key': 'name:示例甄选', 'avatar_sig': (pat_room * 0.62).tolist()}) == 'uncertain')
        check('room_key_strong_match：相等/丢尾字截断→True；4/8、2/7、4/6 矩阵前缀→False',
              room_key_strong_match('name:示例食品旗舰店', 'name:示例食品旗舰店') is True
              and room_key_strong_match('name:示例食品旗舰店', 'name:示例食品旗舰') is True
              and room_key_strong_match('name:示例甄选', 'name:示例甄选美丽生活') is False
              and room_key_strong_match('name:示例', 'name:示例食品旗舰店') is False
              and room_key_strong_match('name:示例甄选', 'name:示例甄选自营') is False
              and room_key_matches('name:示例甄选', 'name:示例甄选美丽生活') is True)
        api.current_room = {'key': 'session:boot-1', 'name': '未识别'}
        api.capture_avatar_signature = lambda: None
        check('OCR 失败回退 session 键→uncertain 而非换房',
              api.classify_room_match({'room_key': 'name:主播甲'}) == 'uncertain')
        api.current_room = {'key': 'name:主播乙', 'name': '主播乙'}
        check('名字不同且无头像→mismatch', api.classify_room_match({'room_key': 'name:主播甲'}) == 'mismatch')
        rec = {'room_key': 'name:主播甲', 'avatar_sig': np.full((16, 16), 120, dtype=np.float32).tolist()}
        api.capture_avatar_signature = lambda: np.full((16, 16), 90, dtype=np.float32)
        check('头像变暗 30 级→uncertain（遮罩场景）', api.classify_room_match(rec) == 'uncertain')
        api.capture_avatar_signature = lambda: np.full((16, 16), 20, dtype=np.float32)
        check('头像差异 100 级→mismatch', api.classify_room_match(rec) == 'mismatch')
        pattern = (np.arange(256).reshape(16, 16).astype(np.float32) % 180) + 10
        rec2 = {'room_key': 'name:主播甲', 'avatar_sig': pattern.tolist()}
        api.capture_avatar_signature = lambda: pattern * 0.62
        check('整体压暗但结构相关→uncertain 而非换房', api.classify_room_match(rec2) == 'uncertain')

        # ---------- 2) 首页误判与直播间判定 ----------
        api2 = FudaiEngine.__new__(FudaiEngine)
        api2.resolution_ratio_y = 2160
        api2.operation = mock.Mock()
        api2.operation.ocr_region.side_effect = ['', '直播团购 某城市 关注 商城 推荐', '首页朋友']
        api2._remember_live_avatar = lambda: None
        check('首页顶部标签栏不再误判为直播间', api2.check_in_live_room() is False)
        api2.operation.ocr_region.side_effect = ['', 'Q囍关注', '说点什么.']
        api2.find_ocr_text_boxes = lambda *a, **kw: [
            {'text': '2.1万', 'cx': 551, 'cy': 2002}, {'text': '263', 'cx': 702, 'cy': 2003},
            {'text': '422', 'cx': 853, 'cy': 2002}, {'text': '2584', 'cx': 1005, 'cy': 2002}]
        check('图文/视频推荐页（底部点赞计数）不误判为直播间', api2.check_in_live_room() is False)
        api2.operation.ocr_region.side_effect = ['', '某品牌A.关注48品牌', '说点什么...']
        api2.find_ocr_text_boxes = lambda *a, **kw: [{'text': '说点什么...', 'cx': 160, 'cy': 1958}]
        check('无强标识但底部为直播间输入框且无计数→仍判直播间', api2.check_in_live_room() is True)
        api2.operation.ocr_region.side_effect = ['', '品牌服饰D 抖音旗舰 关注 小时榜', '']
        check('品牌旗舰头部仍识别为直播间', api2.check_in_live_room() is True)

        # ---------- 3) 倒计时 ----------
        ts_base = 1_798_300_000.0
        op = AdbDevice(data_dir=data_dir)
        cd_long = op.parse_countdown('15:22', ts_base)
        check('15 分钟倒计时不再被截断为 14:50', cd_long and cd_long[0] == 922 and abs(cd_long[1] - (ts_base + 922)) < 1e-6, cd_long)
        check('超过 1 小时的异常读数直接拒绝', op.parse_countdown('61:00', ts_base) is False)
        check('倒计时格式异常拒绝', op.parse_countdown('没有时间') is False)

        # ---------- 4) 安全点击网关（整宽弹窗扫描 + 文字框坐标判定） ----------
        api3 = FudaiEngine.__new__(FudaiEngine)
        api3.device_id = 'offline'
        api3.resolution_ratio_x, api3.resolution_ratio_y = 1080, 2160
        api3.risk_config = {'forbidden_buttons': ['立即购买', '领取']}
        api3.operation = mock.Mock()
        api3.save_fail_snapshot = lambda reason: None
        api3.find_ocr_text_boxes = mock.Mock(return_value=[
            {'text': '立即购买', 'cx': 540, 'cy': 1458, 'x1': 462, 'y1': 1434, 'x2': 618, 'y2': 1482}])
        blocked = api3.safe_click_point(540, 1458, action='close_result', context='test')
        check('落点压在禁点词文字框上时拒绝点击', blocked is False and api3.operation.tap.call_count == 0)
        api3.find_ocr_text_boxes = mock.Mock(return_value=[
            {'text': '×', 'cx': 540, 'cy': 1458, 'x1': 528, 'y1': 1446, 'x2': 552, 'y2': 1470}])
        allowed = api3.safe_click_point(540, 1458, action='close_result', context='test')
        check('落点安全时正常点击', allowed is True and api3.operation.tap.call_count == 1)
        api3.find_ocr_text_boxes = mock.Mock(side_effect=RuntimeError('ocr down'))
        failed = api3.safe_click_point(540, 1458, action='close_result', context='test_ocr_down')
        check('落点校验 OCR 异常时按 fail-closed 拒绝点击（不盲点原坐标）',
              failed is False and api3.operation.tap.call_count == 1)

        # 同一弹窗里禁词按钮在别处（X 在下方）→ 点 X 不被误拦
        api3.find_ocr_text_boxes = mock.Mock(return_value=[
            {'text': '立即购买', 'cx': 540, 'cy': 1200, 'x1': 462, 'y1': 1176, 'x2': 618, 'y2': 1224},
            {'text': '×', 'cx': 540, 'cy': 1458, 'x1': 528, 'y1': 1446, 'x2': 552, 'y2': 1470}])
        allowed2 = api3.safe_click_point(540, 1458, action='close_result', context='test_x_beside_forbidden')
        check('同一弹窗内禁词按钮在别处时，点 X 不被误拦（按文字框坐标判定）',
              allowed2 is True and api3.operation.tap.call_count == 2)

        # 扫描区来自 profile；首扫读空→二值化补扫命中→拦；两次都空→放行
        api3.operation.tap.reset_mock()
        scan_calls = []

        def _fake_scan(box, picname, change_color=0):
            scan_calls.append((tuple(box), picname, change_color))
            if change_color == 0:
                return []
            return [{'text': '领取', 'cx': 540, 'cy': 1234, 'x1': 510, 'y1': 1210, 'x2': 570, 'y2': 1258}]

        api3.find_ocr_text_boxes = mock.Mock(side_effect=_fake_scan)
        api3.profile = dict(DEVICE_PROFILE)
        api3.profile['safe_click_scan_crop'] = (1, 2, 3, 4)
        rescan_blocked = api3.safe_click_point(540, 1234, action='close_result', context='test_rescan')
        check('整窗扫描区来自 profile；首扫读空→二值化补扫命中禁词→拒绝点击',
              rescan_blocked is False and api3.operation.tap.call_count == 0
              and scan_calls[0] == ((1, 2, 3, 4), 'safe_click_scan', 0)
              and len(scan_calls) == 2 and scan_calls[1][2] == 1, scan_calls)
        api3.find_ocr_text_boxes = mock.Mock(return_value=[])
        allowed3 = api3.safe_click_point(540, 1234, action='close_result', context='test_empty')
        check('整窗与二值化补扫都读空时放行（OCR 固有限制）', allowed3 is True and api3.operation.tap.call_count == 1)

        # 纯规则函数：forbidden_word_hit_at_point
        from panel_policy import forbidden_word_hit_at_point
        boxes_fw = [
            {'text': '恭喜获得优惠券', 'x1': 200, 'y1': 600, 'x2': 880, 'y2': 660},
            {'text': '立即购买', 'x1': 300, 'y1': 1176, 'x2': 780, 'y2': 1224},
            {'text': '我知道了', 'x1': 420, 'y1': 1280, 'x2': 660, 'y2': 1330},
        ]
        h1 = forbidden_word_hit_at_point(boxes_fw, 540, 1200, ['立即购买', '领取'])
        check('宽按钮文字框覆盖落点→命中禁词（不再被 140px 小窗切字漏过）', bool(h1) and h1[0] == '立即购买')
        check('禁词框离落点较远时点“我知道了”不误拦',
              forbidden_word_hit_at_point(boxes_fw, 540, 1305, ['立即购买', '领取']) is None)
        check('禁词框外扩 pad 边界内命中、边界外不命中',
              forbidden_word_hit_at_point([{'text': '领取', 'x1': 500, 'y1': 1200, 'x2': 580, 'y2': 1240}], 500, 1177, ['领取'], pad=24) is not None
              and forbidden_word_hit_at_point([{'text': '领取', 'x1': 500, 'y1': 1200, 'x2': 580, 'y2': 1240}], 500, 1175, ['领取'], pad=24) is None)
        check('空 OCR 结果/无禁词列表→放行',
              forbidden_word_hit_at_point([], 540, 1234, ['领取']) is None and forbidden_word_hit_at_point(boxes_fw, 540, 1200, []) is None)

        # ---------- 5) 面板解析边界 ----------
        rp_info = api.parse_fudai_panel_items([
            {'text': '（7569852366）的团粉红包', 'cx': 496, 'cy': 863},
            {'text': '价值', 'cx': 418, 'cy': 962}, {'text': '99', 'cx': 471, 'cy': 958},
            {'text': '抢', 'cx': 540, 'cy': 1186}, {'text': '需灯牌', 'cx': 540, 'cy': 1404},
            {'text': '送灯牌可抢红包', 'cx': 540, 'cy': 1335},
        ])
        check('团粉红包/需灯牌红包识别为红包弹层', rp_info['kind'] == 'red_packet' and not rp_info['is_panel'])
        normal_with_rp_comment = api.parse_fudai_panel_items([
            {'text': '福袋', 'cx': 540, 'cy': 950},
            {'text': '倒计时 03:00', 'cx': 540, 'cy': 1200},
            {'text': '发送评论：抢红包啦兄弟们', 'cx': 300, 'cy': 1500},
            {'text': '去发表评论', 'cx': 540, 'cy': 1850},
        ])
        check('评论内容含“抢红包”不被误判为红包弹层',
              normal_with_rp_comment['kind'] == 'normal' and normal_with_rp_comment['is_panel'],
              normal_with_rp_comment['kind'])
        toast_info = api.parse_fudai_panel_items([
            {'text': '福袋', 'cx': 540, 'cy': 950},
            {'text': '测试号加入粉丝团成为第147450名“某主播', 'cx': 590, 'cy': 1655},
        ])
        check('公屏加入粉丝团提示条不误判为面板按钮', toast_info['kind'] == 'none' and not toast_info['is_panel'])
        api.risk_config = {'skip_conditions': ['开通店铺会员', '钻石', '绑定银行卡', '下单']}
        cond = api.strip_comment_from_cond('发送评论：钻石免费送 加入粉丝团', '钻石免费送')
        check('预填评论里的“钻石”不误触发跳过条件', api.match_skip_condition(cond) is None)
        cond2 = api.strip_comment_from_cond('发送评论：你好 开通店铺会员', '你好')
        check('真实任务条件仍命中跳过词', api.match_skip_condition(cond2) == '开通店铺会员')

        # ---------- 6) 粉丝团花钻保护 ----------
        d_ok = api.decide_fanclub_dialog([
            {'text': '加入粉丝团', 'cx': 540, 'cy': 700},
            {'text': '消耗1抖币', 'cx': 540, 'cy': 900},
            {'text': '确认加入', 'cx': 540, 'cy': 1500},
        ])
        check('粉丝团1抖币弹窗允许确认加入', d_ok['action'] == 'confirm' and d_ok['y'] == 1500)
        d_recharge = api.decide_fanclub_dialog([
            {'text': '加入粉丝团余额不足请充值', 'cx': 540, 'cy': 700},
            {'text': '确认支付6元', 'cx': 540, 'cy': 1500},
        ])
        check('粉丝团弹窗遇现金充值直接拒绝', d_recharge['action'] == 'refuse')
        d_diamond10 = api.decide_fanclub_dialog([
            {'text': '加入粉丝团需10钻石', 'cx': 540, 'cy': 700},
            {'text': '确认加入', 'cx': 540, 'cy': 1500},
        ])
        check('无动词的“10钻石”费用同样拒绝', d_diamond10['action'] == 'refuse')
        d_prize = api.decide_fanclub_dialog([
            {'text': '总100钻石', 'cx': 850, 'cy': 1190},
            {'text': '消耗1抖币', 'cx': 540, 'cy': 1450},
            {'text': '加入粉丝团', 'cx': 180, 'cy': 1700},
            {'text': '确认加入', 'cx': 540, 'cy': 1860},
        ])
        check('背景奖品“总100钻石”不当作费用误拒（带1抖币证据时正常确认）', d_prize['action'] == 'confirm')
        d_no_amount = api.decide_fanclub_dialog([
            {'text': '加入粉丝团', 'cx': 540, 'cy': 700},
            {'text': '确认加入', 'cx': 540, 'cy': 1500},
        ])
        check('弹窗没有任何金额证据时拒绝确认（fail-closed，不再盲点确认加入）',
              d_no_amount['action'] == 'refuse', d_no_amount)
        d_space = api.decide_fanclub_dialog([
            {'text': '加入粉丝团', 'cx': 540, 'cy': 700},
            {'text': '消耗 1 抖 币', 'cx': 540, 'cy': 900},
            {'text': '确认加入', 'cx': 540, 'cy': 1500},
        ])
        check('金额被 OCR 读成带空格“1 抖 币”时仍能确认 1 钻', d_space['action'] == 'confirm', d_space)
        already_d = api.decide_fanclub_dialog([
            {'text': '总100钻石', 'cx': 850, 'cy': 1190},
            {'text': '加入粉丝团', 'cx': 180, 'cy': 1700},
            {'text': '已达成', 'cx': 930, 'cy': 1700},
            {'text': '已加入粉丝团', 'cx': 540, 'cy': 1850},
        ])
        check('面板显示已达成时不误判背景奖品100钻石为费用', already_d['action'] == 'already_joined')
        zero_yuan = api.decide_fanclub_dialog([{'text': '某品牌专用清洗剂0元带走', 'cx': 500, 'cy': 980},
                                               {'text': '58人成功参与', 'cx': 500, 'cy': 880}])
        check('奖品文案0元带走不误判现金充值拒绝', zero_yuan['action'] == 'none')

        # 花钻预算持久化（按逻辑日）
        api4 = FudaiEngine.__new__(FudaiEngine)
        api4.risk_config = {'fanclub_daily_coin_limit': 2}
        api4.runtime_state = {'date': api4._today_str(), 'daily_join_count': 0, 'fanclub_coin_spent': 0}
        api4.runtime_state_path = os.path.join(data_dir, 'fanclub_state.json')
        api4.save_runtime_state = lambda: None
        b0 = api4.fanclub_coin_budget_left()
        api4.inc_fanclub_coin_spent()
        api4.inc_fanclub_coin_spent()
        b1 = api4.fanclub_coin_budget_left()
        check('花钻预算按日持久化并拦截超额', b0 == 2 and b1 == 0 and api4.runtime_state['fanclub_coin_spent'] == 2, (b0, b1))

        # 确认后未核验到“已加入”→ 返回 None 且不重复点确认
        api5 = FudaiEngine.__new__(FudaiEngine)
        api5.device_id = 'offline'
        api5.operation = mock.Mock()
        api5.risk_config = {}
        api5._fanclub_coin_spent_count = 0
        api5._fanclub_draw_spent = 0
        api5.runtime_state = {}
        api5.inc_fanclub_coin_spent = mock.Mock()
        with mock.patch.object(api5, 'find_ocr_text_boxes',
                               side_effect=[[{'text': '消耗1抖币', 'cx': 540, 'cy': 1200}, {'text': '确认加入', 'cx': 500, 'cy': 1480}],
                                            [{'text': '直播间画面', 'cx': 100, 'cy': 100}],
                                            [{'text': '直播间画面', 'cx': 100, 'cy': 100}]]):
            r5 = api5.handle_fanclub_join_click(540, 1862)
        coin5 = [c for c in api5.operation.tap.call_args_list if c.kwargs.get('action') == 'fanclub_coin']
        check('1钻确认后未核验到已加入→None 且只点一次确认',
              r5 is None and len(coin5) == 1 and api5.operation.press_back.call_count == 0, r5)

        # 确认后核验到已加入→True
        api6 = FudaiEngine.__new__(FudaiEngine)
        api6.device_id = 'offline'
        api6.operation = mock.Mock()
        api6.risk_config = {}
        api6._fanclub_coin_spent_count = 0
        api6._fanclub_draw_spent = 0
        api6.runtime_state = {}
        api6.inc_fanclub_coin_spent = mock.Mock()
        with mock.patch.object(api6, 'find_ocr_text_boxes',
                               side_effect=[[{'text': '消耗1抖币', 'cx': 540, 'cy': 1200}, {'text': '确认加入', 'cx': 500, 'cy': 1480}],
                                            [{'text': '已加入粉丝团', 'cx': 540, 'cy': 1700}]]):
            r6 = api6.handle_fanclub_join_click(540, 1862)
        check('1钻确认并核验到已加入→True', r6 is True)

        # 花钻记账必须先于点击（点击后进程被杀/崩溃也不会漏记这一次，日上限不被穿透）
        order10 = []
        api10 = FudaiEngine.__new__(FudaiEngine)
        api10.device_id = 'offline'
        api10.operation = mock.Mock()
        api10.operation.tap = mock.Mock(side_effect=lambda *a, **kw: order10.append('click:' + str(kw.get('action'))))
        api10.operation.wait = mock.Mock()
        api10.risk_config = {}
        api10._fanclub_coin_spent_count = 0
        api10._fanclub_draw_spent = 0
        api10.runtime_state = {'date': api10._today_str(), 'daily_join_count': 0, 'fanclub_coin_spent': 0}
        api10.runtime_state_path = os.path.join(data_dir, 'fanclub_order_state.json')
        api10.save_runtime_state = lambda: None
        _orig_inc10 = api10.inc_fanclub_coin_spent
        api10.inc_fanclub_coin_spent = lambda: (order10.append('inc'), _orig_inc10())[1]
        with mock.patch.object(api10, 'find_ocr_text_boxes',
                               side_effect=[[{'text': '消耗1抖币', 'cx': 540, 'cy': 1200}, {'text': '确认加入', 'cx': 500, 'cy': 1480}],
                                            [{'text': '已加入粉丝团', 'cx': 540, 'cy': 1700}]]):
            api10.handle_fanclub_join_click(540, 1862)
        check('花钻记账先于点击“确认加入”（防点后进程被杀漏记）',
              order10.index('inc') < order10.index('click:fanclub_coin')
              and order10.count('click:fanclub_coin') == 1, order10)

        order11 = []
        api11 = FudaiEngine.__new__(FudaiEngine)
        api11.device_id = 'offline'
        api11.operation = mock.Mock()
        api11.operation.tap = mock.Mock(side_effect=lambda *a, **kw: order11.append('click:' + str(kw.get('action'))))
        api11.operation.wait = mock.Mock()
        api11.risk_config = {'fanclub_daily_coin_limit': 20, 'fanclub_host_cooldown_days': 0}
        api11.current_room = {'key': 'name:主播甲', 'name': '主播甲'}
        api11._fanclub_coin_spent_count = 0
        api11._fanclub_draw_spent = 0
        api11.runtime_state = {'date': api11._today_str(), 'daily_join_count': 0, 'fanclub_coin_spent': 0, 'fanclub_host_spend': {}}
        api11.runtime_state_path = os.path.join(data_dir, 'fanclub_order_state2.json')
        api11.save_runtime_state = lambda: None
        api11.safe_click_point = mock.Mock(return_value=True)
        api11.profile = dict(DEVICE_PROFILE)
        api11.profile['panel_outside_close_point'] = (135, 246)
        api11.profile['fanclub_drawer_crop'] = (11, 22, 33, 44)
        api11.profile['fanclub_dialog_crop'] = (55, 66, 77, 88)
        _orig_inc11 = api11.inc_fanclub_coin_spent
        api11.inc_fanclub_coin_spent = lambda: (order11.append('inc'), _orig_inc11())[1]
        drawer1 = [{'text': '粉丝团灯牌', 'cx': 300, 'cy': 800},
                   {'text': '1钻', 'cx': 200, 'cy': 1200},
                   {'text': '赠送', 'cx': 540, 'cy': 1800}]
        drawer2 = drawer1 + [{'text': '已加入粉丝团', 'cx': 540, 'cy': 900}]
        m_ocr11 = mock.Mock(side_effect=[drawer1, drawer2, drawer2])
        with mock.patch.object(api11, 'find_ocr_text_boxes', new=m_ocr11):
            r11 = api11.complete_fanclub_drawer_1diamond()
        check('花钻记账先于点击“赠送”（1钻抽屉路径）且额度已入账',
              r11 is True and order11.index('inc') < order11.index('click:fanclub_coin')
              and order11.count('click:fanclub_coin') == 1 and api11.runtime_state.get('fanclub_coin_spent') == 1,
              (order11, api11.runtime_state.get('fanclub_coin_spent')))
        check('抽屉路径的裁剪框与关闭点来自 profile（假 profile 生效）',
              m_ocr11.call_args_list[0].args[0] == (11, 22, 33, 44)
              and m_ocr11.call_args_list[2].args[0] == (55, 66, 77, 88)
              and any(c.args[:2] == (135, 246) for c in api11.safe_click_point.call_args_list),
              ([c.args[:2] for c in api11.safe_click_point.call_args_list], [c.args[0] for c in m_ocr11.call_args_list]))

        # ---------- 7) 参与循环幂等与核验 ----------
        def mk_info(btn, fc=False, comment='点点关注点点赞'):
            return {'kind': 'normal', 'is_panel': True, 'is_centered': False, 'full_text': '福袋 倒计时',
                    'time_text': '03:00', 'content_text': '发送评论', 'prize_raw': '总100钻石',
                    'button': (btn, 540, 1856) if btn else None, 'btn_text': btn,
                    'fanclub_unmet': fc, 'expected_comment': comment, 'tasks_text': ''}

        api7 = FudaiEngine.__new__(FudaiEngine)
        api7.device_id = 'offline'
        api7.profile = DEVICE_PROFILE
        api7.operation = mock.Mock()
        api7.operation.tap = mock.Mock()
        api7.operation.wait = mock.Mock()
        api7._current_candidate_tap = None
        with (mock.patch.object(api7, 'parse_open_fudai_panel', side_effect=lambda: mk_info('参与抽奖')),
              mock.patch.object(api7, 'is_fudai_panel_open', return_value=False),
              mock.patch.object(api7, 'close_any_fudai_dialog', return_value=True),
              mock.patch.object(api7, 'match_skip_condition', return_value=None)):
            r7 = api7.run_fudai_participation(180)
        task_clicks = [c for c in api7.operation.tap.call_args_list if c.kwargs.get('action') == 'send_comment']
        check('“参与抽奖”按钮面板未刷新时不连点', r7 is True and len(task_clicks) == 1, len(task_clicks))

        api8 = FudaiEngine.__new__(FudaiEngine)
        api8.operation = mock.Mock()
        api8.device_id = 'offline'
        api8._expected_comment = ''
        api8.is_fudai_panel_open = lambda: True
        api8.operation.ocr_region.return_value = '参与条件 发送评论 已达成 加入粉丝团 未达成'
        check('多任务只完成一项（仍有未达成）→suspected', api8.verify_participation() == 'suspected')
        api8.operation.ocr_region.return_value = '参与条件 已达成 发送评论 已达成'
        check('任务全部已达成→joined', api8.verify_participation() == 'joined')

        # ---------- 8) 低电量分支可运行 ----------
        api9 = FudaiEngine.__new__(FudaiEngine)
        api9.device_id = 'offline'
        api9.operation = mock.Mock()
        api9.operation.get_battery_info.side_effect = [(20, False), (60, True)]
        api9._last_ui_error = ''
        api9.publish_ui = mock.Mock()
        api9.sleep_interruptible = mock.Mock()
        api9.in_night_time = lambda: False
        api9.check_battery_level()
        check('低电量暂停后恢复不抛异常且清空错误',
              api9.sleep_interruptible.call_count == 1 and api9._last_ui_error == '')
        api9b = FudaiEngine.__new__(FudaiEngine)
        api9b.device_id = 'offline'
        api9b.operation = mock.Mock()
        api9b.operation.get_battery_info.return_value = (20, False)
        api9b._last_ui_error = ''
        api9b.publish_ui = mock.Mock()
        api9b.sleep_interruptible = mock.Mock()
        api9b.in_night_time = lambda: True
        api9b.check_battery_level()
        check('夜间低电量不进入长等待', api9b.sleep_interruptible.call_count == 0)
        api9c = FudaiEngine.__new__(FudaiEngine)
        api9c.device_id = 'offline'
        api9c.operation = mock.Mock()
        api9c.operation.get_battery_info.return_value = (80, True)
        api9c.risk_config = {'battery_check_interval_sec': 60}
        api9c._last_ui_error = ''
        api9c._last_battery_check = 0.0
        api9c.publish_ui = mock.Mock()
        api9c.sleep_interruptible = mock.Mock()
        api9c.in_night_time = lambda: False
        api9c.check_battery_level()
        api9c.check_battery_level()
        check('电量检查按间隔限流：60秒内第二次调用不读电量也不强制写UI',
              api9c.operation.get_battery_info.call_count == 1 and api9c.publish_ui.call_count == 1,
              (api9c.operation.get_battery_info.call_count, api9c.publish_ui.call_count))
        safe_op = AdbDevice(data_dir=data_dir)
        with mock.patch('subprocess.run', return_value=mock.Mock(stdout='', stderr='', returncode=1)):
            check('adb 异常时电量读取返回 -1 不崩溃', safe_op.battery_percent('offline') == -1)

        # ---------- 9) 桌面状态快照 ----------
        ui_store = DrawStateStore(os.path.join(data_dir, 'ui-strip'))
        ui_store.add_or_update({
            'room_key': 'name:甲', 'room_name': '甲', 'slot': 0, 'type': 'normal',
            'prize': '奖品', 'draw_ts': now + 100, 'participation_status': 'joined',
            'avatar_sig': np.ones((16, 16), dtype=np.float32).tolist(),
        })
        publisher = UiStatePublisher(os.path.join(data_dir, 'ui-strip'))
        publisher.publish(ui_store, running=True, run_status='running', current_room={'name': '甲'},
                          daily_joined=1, daily_limit=20)
        ui = read_json(os.path.join(data_dir, 'ui-strip', 'ui_state.json'), {})
        check('桌面快照剥离头像数组（避免几十 KB 冗余写入）',
              ui['pending'] and 'avatar_sig' not in ui['pending'][0])
        check('桌面快照默认带空 device_layout 字段（旧调用方兼容）', ui.get('device_layout') == {})
        ui_layout = dict(ui, device_layout={
            'model': 'MIX 2S', 'resolution': [1080, 2160], 'density': 440, 'nav_mode': 2,
            'source': 'preset', 'calibrated': False, 'top_delta': 0, 'bottom_delta': 0,
            'douyin_version': '41.7.0',
            'anchor_status': 'ok', 'anchor_message': '一致', 'anchor_checked_ts': 1798699484,
            'anchors': {
                'top': {'found': True, 'text': '带货总榜', 'actual_y': 252, 'expected_y': 252, 'delta': 0, 'kind': 'alt'},
                'bottom': {'found': True, 'text': '说点什么...', 'actual_y': 1956, 'expected_y': 1958, 'delta': -2, 'kind': 'primary'},
            },
        })
        lt = layout_text(ui_layout)
        check('桌面布局摘要：预设/未校准/锚点自检通过（含时间）',
              '设备：MIX 2S · 1080×2160 · 440dpi · 手势导航' in lt
              and '预设布局 · 未校准 · 锚点自检通过' in lt, lt)
        ld = layout_detail_text(ui_layout)
        check('桌面锚点明细：顶部备用锚点/底部偏差/抖音版本',
              '顶部“带货总榜”y=252/期望252(Δ0/备用锚点)' in ld
              and '底部“说点什么...”y=1956/期望1958(Δ-2)' in ld
              and '抖音 41.7.0' in ld, ld)
        ui_layout_cal = {'device_layout': {
            'model': 'TestPhone', 'resolution': [1080, 2400], 'density': 440, 'nav_mode': None,
            'source': 'formula', 'calibrated': True, 'top_delta': 50, 'bottom_delta': -20,
            'anchor_status': 'calibrated', 'anchor_checked_ts': 1798699484,
        }}
        lt2 = layout_text(ui_layout_cal)
        check('桌面布局摘要：锚点换算/已校准偏移/自检已校准',
              'TestPhone · 1080×2400 · 440dpi' in lt2 and '手势' not in lt2
              and '锚点换算 · 已校准(上+50/下-20) · 锚点自检已校准' in lt2, lt2)
        check('桌面布局摘要：缺 device_layout 时提示等待上报', layout_text({}) == '设备/布局：等待主程序上报')
        ui_layout_cal['device_layout'].update({'anchors': {'top': {'found': False}, 'bottom': {'found': False}}})
        ld_none = layout_detail_text(ui_layout_cal)
        check('桌面锚点明细：未命中时显示未命中，缺数据时提示等待上报',
              '顶部未命中' in ld_none and '底部未命中' in ld_none
              and layout_detail_text({}) == '锚点自检：等待主程序上报', ld_none)
        check('倒计时正常格式', format_countdown(now + 65, now) == '01:05')
        check('倒计时归零不是未中奖', format_countdown(now - 1, now) == '开奖确认中')
        check('主程序短时忙碌60秒内不误报无响应', '无响应' not in run_view({'running': True, 'heartbeat_at': now - 60}, now)[0])
        check('主程序心跳超过90秒过期提示无响应', '无响应' in run_view({'running': True, 'heartbeat_at': now - 100}, now)[0])
        check('夜间停跑状态可见', '夜间停跑' in run_view({'running': True, 'run_status': 'night_stop', 'heartbeat_at': now}, now)[0])
        check('设备丢失/人工验证状态可见',
              '设备' in run_view({'running': True, 'run_status': 'device_lost', 'heartbeat_at': now}, now)[0]
              and '验证' in run_view({'running': True, 'run_status': 'captcha', 'heartbeat_at': now}, now)[0])

        # ---------- 10) OCR 超时 ----------
        worker = RestartableOCR(timeout=0.3, init_timeout=1)
        ctx = mp.get_context('spawn')

        def start_silent():
            worker._conn, child = ctx.Pipe(True)
            worker._process = ctx.Process(target=_silent_worker, args=(child,), daemon=True)
            worker._process.start()
            try:
                child.close()
            except Exception:
                pass
        worker._start = start_silent
        try:
            worker.predict(np.zeros((2, 2), dtype=np.uint8))
            timed_out = False
        except OcrTimeoutError:
            timed_out = True
        check('OCR 卡死超时并终止子进程', timed_out and worker.restarts == 1 and
              (worker._process is None or not worker._process.is_alive()))
        worker.close()

        # ---------- 11) 重启恢复 / 状态恢复 ----------
        old_store = DrawStateStore(os.path.join(data_dir, 'expired'))
        old_store.add_or_update({'room_key': 'name:甲', 'room_name': '甲', 'slot': 0, 'type': 'normal',
                                 'prize': '旧奖品', 'draw_ts': now - 500})
        restorer = FudaiEngine.__new__(FudaiEngine)
        restorer.draw_store = old_store
        restorer.restore_pending_draws()
        check('重启错过开奖记为结果未确认', not old_store.pending and
              old_store.history[-1]['result_status'] == 'unknown')

    # ---------- 12) 奖池优先级 / 10钻档位 / 看播任务 / 防困房自锁 ----------
    def mk_policy_api():
        a = FudaiEngine.__new__(FudaiEngine)
        a.risk_config = {
            'min_diamond_pool_total': 11, 'allow_unknown_prize': True,
            'diamond_max_remaining_sec': 240, 'physical_max_remaining_sec': 600,
            'unknown_max_remaining_sec': 300, 'max_watch_task_minutes': 10,
            'watch_time_buffer_sec': 45, 'watch_poll_interval_sec': 20,
            'max_joins_per_room': 2, 'room_max_dwell_min': 15,
            'skip_conditions': ['开通店铺会员', '钻石', '绑定银行卡', '下单'],
        }
        a.target_keywords = []
        a.skip_keywords = []
        a._room_stats = {'enter_ts': time.time(), 'joins': 0}
        return a

    # 12.1 真实面板结构复刻：总100钻石/10个福袋（3人已参加） → 单份 10 钻，必须拒绝
    boxes_panel_10 = [
        {'text': '福袋', 'cx': 540, 'cy': 990},
        {'text': '3人已参加', 'cx': 540, 'cy': 1065},
        {'text': '09:28', 'cx': 220, 'cy': 1230},
        {'text': '总100钻石', 'cx': 780, 'cy': 1230},
        {'text': '10个福袋', 'cx': 800, 'cy': 1290},
        {'text': '参与条件', 'cx': 170, 'cy': 1405},
        {'text': '点亮粉丝团', 'cx': 260, 'cy': 1480},
        {'text': '已达成', 'cx': 905, 'cy': 1480},
        {'text': '发送评论：关注莎莎学做铁板烧', 'cx': 420, 'cy': 1545},
        {'text': '未达成', 'cx': 905, 'cy': 1545},
        {'text': '去发表评论', 'cx': 540, 'cy': 1870},
    ]
    a_p = mk_policy_api()
    info10 = a_p.parse_fudai_panel_items(boxes_panel_10)
    check('面板解析出人数/份数/总钻/单份钻/奖品类型',
          info10['joined_count'] == 3 and info10['prize_count'] == 10 and info10['total_diamonds'] == 100
          and info10['per_unit_diamond'] == 10.0 and info10['prize_class'] == 'diamond',
          (info10['joined_count'], info10['prize_count'], info10['total_diamonds'], info10['per_unit_diamond']))
    check('总100钻/10份拼盘（虽单份10钻但名额多）放行',
          a_p.evaluate_prize_policy(info10, 'normal', 90)[0] == 'ok')
    # 总500钻/50份（50个名额各10钻）也放行
    info500 = dict(info10, prize_raw='总500钻石', total_diamonds=500, prize_count=50, per_unit_diamond=10.0)
    check('总500钻/50份多人拼盘放行',
          a_p.evaluate_prize_policy(info500, 'normal', 120)[0] == 'ok')
    # “总10钻石/1个福袋”寒酸包 → 拒
    info_small = dict(info10, prize_raw='总10钻石', total_diamonds=10, prize_count=1, per_unit_diamond=10.0)
    check('“总10钻/1个福袋”寒酸包被拒',
          a_p.evaluate_prize_policy(info_small, 'normal', 90)[1] == 'skipped_content')
    # 总100钻/2份 → 放行；倒计时 400s > 240s → wait（不整场忽略）
    info20 = dict(info10, prize_count=2, per_unit_diamond=50.0)
    check('总100钻石倒计时在 240s 内放行', a_p.evaluate_prize_policy(info20, 'normal', 120)[0] == 'ok')
    act_wait, code_wait, _ = a_p.evaluate_prize_policy(info20, 'normal', 400)
    check('钻石拼盘倒计时超 240s 时只延后重评（wait）', (act_wait, code_wait) == ('wait', 'skip_max_remaining'))
    # 份数未识别但总10钻石 → 拒；份数未识别但总100钻石 → 放行
    check('份数未识别但总10钻石仍拒绝',
          a_p.evaluate_prize_policy({'prize_class': 'diamond', 'total_diamonds': 10, 'prize_raw': '总10钻石'}, 'normal', 60)[0] == 'skip')
    check('份数未识别但总100钻石放行',
          a_p.evaluate_prize_policy({'prize_class': 'diamond', 'total_diamonds': 100, 'prize_raw': '总100钻石'}, 'normal', 60)[0] == 'ok')
    # 份数 OCR 误读为 1 也不会误杀“总500钻石”（按总池判定的核心价值）
    check('份数误读为 1 也不误杀总500钻石',
          a_p.evaluate_prize_policy({'prize_class': 'diamond', 'total_diamonds': 500, 'prize_count': 1, 'per_unit_diamond': 500.0}, 'normal', 60)[0] == 'ok')

    # 12.2 纯实物优先：不卡人数/份数比，600s 内可参与；黑白名单与优先级
    info_phys = {'prize_class': 'physical', 'prize_raw': '红米Note手机0元带走', 'total_diamonds': None,
                 'joined_count': 5000, 'prize_count': 1}
    check('纯实物大奖即使 5000 人抢也放行（不卡人数比）',
          a_p.evaluate_prize_policy(info_phys, 'super', 580)[0] == 'ok')
    a_p.target_keywords = ['手机']
    check('白名单配置非空时，未命中白名单的钻石福袋优先被 P1 拦截',
          a_p.evaluate_prize_policy(info20, 'normal', 60)[1] == 'skipped_content')
    a_p.target_keywords = ['钻石']
    check('白名单写“钻石”也不能突破 P3 的“总10钻寒酸包”硬底线',
          a_p.evaluate_prize_policy(info_small, 'normal', 60)[1] == 'skipped_content')
    a_p.target_keywords = []
    a_p.skip_keywords = ['手机']
    check('不想要黑名单优先级高于实物放行',
          a_p.evaluate_prize_policy(info_phys, 'super', 300)[1] == 'skipped_content')
    a_p.skip_keywords = []

    # 12.3 跳过词按行隔离：粉丝团行的“1钻石”豁免不影响另一行的“10钻石”扣费任务
    info_rows = {
        'expected_comment': '', 'content_text': '加入粉丝团（1钻石） 送出10钻石礼物',
        'tasks': [{'text': '加入粉丝团（1钻石）', 'done': False}, {'text': '送出10钻石礼物', 'done': False}],
        'prize_class': 'physical', 'prize_raw': '保温杯0元带走',
    }
    check('任务行独立匹配跳过词：一行粉丝团不豁免另一行花钻任务',
          a_p.check_task_rows_skip(info_rows) == '钻石' and a_p.evaluate_prize_policy(info_rows, 'normal', 600)[0] == 'skip')
    info_fc_only = dict(info_rows, tasks=[{'text': '加入粉丝团（1钻石）', 'done': False}])
    check('仅 1 钻粉丝团任务行本身允许通过跳过词检查',
          a_p.check_task_rows_skip(info_fc_only) is None)

    # 12.4 看播任务规则：普通与超级统一剩余时间门槛、超过 10 分钟跳过
    info_w = {'prize_class': 'physical', 'prize_raw': '耳机0元带走', 'watch_unmet': True,
              'watch_minutes': 5, 'watch_remaining_sec': 300}
    check('普通福袋看播 5 分钟但剩余 200s 不足 → 拒绝',
          a_p.evaluate_prize_policy(info_w, 'normal', 200)[1] == 'skipped_time')
    check('看播 5 分钟剩余 400s 充足 → 放行',
          a_p.evaluate_prize_policy(info_w, 'normal', 400)[0] == 'ok')
    info_w12 = dict(info_w, watch_minutes=12, watch_remaining_sec=720)
    check('看播 12 分钟超过 10 分钟上限 → 拒绝',
          a_p.evaluate_prize_policy(info_w12, 'super', 1000)[0] == 'skip')

    # 12.5 看播执行：面板显示开始观看→真实调用观看函数→完成后返回已参与
    a_w = mk_policy_api()
    a_w.device_id = 'offline'
    a_w.operation = mock.Mock()
    a_w._current_candidate_tap = (82, 335)
    seq_w = [
        {'is_panel': True, 'kind': 'normal', 'btn_text': '开始观看', 'button': ('开始观看', 540, 1860),
         'fanclub_unmet': False, 'watch_unmet': True, 'watch_remaining_sec': 60, 'tasks_text': '观看直播1分钟',
         'expected_comment': ''},
        {'is_panel': True, 'kind': 'normal', 'btn_text': '已参与', 'button': ('已参与', 540, 1860),
         'fanclub_unmet': False, 'watch_unmet': False, 'watch_remaining_sec': 0, 'tasks_text': '任务已完成',
         'expected_comment': ''},
    ]
    with mock.patch.object(a_w, 'parse_open_fudai_panel', side_effect=seq_w), \
            mock.patch.object(a_w, 'perform_watch_session', return_value='done') as w_call, \
            mock.patch.object(a_w, 'close_any_fudai_dialog', return_value=True):
        r_w = a_w.run_fudai_participation(200)
    check('看播任务真实执行一次观看流程并在面板显示已参与后结束',
          r_w is True and w_call.call_count == 1 and a_w.operation.tap.call_args_list[0].kwargs.get('action') == 'send_comment')

    # 12.6 看播期间临近其他开奖立即中断，join_bag 不二次核验直接返回 suspected
    a_wi = mk_policy_api()
    a_wi.device_id = 'offline'
    a_wi.operation = mock.Mock()
    a_wi._active_pending_list = [{'draw_ts': time.time() + 10}]
    with mock.patch.object(a_wi, 'close_any_fudai_dialog', return_value=True), \
            mock.patch.object(a_wi, 'publish_ui'), \
            mock.patch.object(a_wi, 'verify_participation') as ver_m:
        w_res = a_wi.perform_watch_session({'watch_remaining_sec': 120})
        a_wi._watch_interrupted_draw = (w_res == 'interrupted_draw')
        a_wi.run_fudai_participation = mock.Mock(return_value=True)
        a_wi._attend_status = 'unknown'
        a_wi.join_bag(200)
    check('看播中遇其他 pending 临近开奖立即中断且不跑全屏核验',
          w_res == 'interrupted_draw' and a_wi._attend_status == 'suspected' and not ver_m.called)

    # 12.7 同房间配额与驻留边界
    a_r = mk_policy_api()
    a_r._room_stats['joins'] = 2
    check('同房间新参与 2 次后配额用尽', not a_r.room_join_quota_left())
    a_r._room_stats['enter_ts'] = time.time() - 16 * 60
    check('同房间驻留超过 15 分钟判定超时', a_r.room_dwell_exceeded())
    a_r.mark_room_changed()
    check('mark_room_changed 重置房间配额和驻留计时',
          a_r.room_join_quota_left() and not a_r.room_dwell_exceeded())

    # 12.8 长按钮文案（>14 字）不再被硬过滤
    long_btn = '点击加入直播粉丝团并关注主播参与抽奖'  # 18 字，含参与抽奖/粉丝团关键词
    info_long = a_p.parse_fudai_panel_items([
        {'text': '福袋', 'cx': 540, 'cy': 990}, {'text': '倒计时', 'cx': 220, 'cy': 1290},
        {'text': '05:00', 'cx': 220, 'cy': 1230}, {'text': '总50钻石', 'cx': 780, 'cy': 1230},
        {'text': long_btn, 'cx': 540, 'cy': 1870},
    ])
    check('超过 14 字的按钮文案仍可识别为面板按钮', bool(info_long.get('btn_text')) and info_long['is_panel'], info_long.get('btn_text'))

    # ---------- 13) 第一梯队新增：统一去留调度 / 双帧防假消失 / 验证码人工恢复 / 人数份数解析 / 主播冷却 ----------
    from scheduler_policy import should_leave_room, can_open_candidate_during_pending

    # 13.1 铁律：有 pending 时任何配额/超时都不允许主动切房
    lv, _ = should_leave_room(pending_count=1, joins=2, dwell_sec=1200, max_joins=2, max_dwell_min=15,
                              elapsed_no_fudai=999, switch_wait=60)
    check('有待开奖时即使同房满配额/超驻留也绝不主动切房', lv is False)
    lv2, r2 = should_leave_room(pending_count=0, joins=2, max_joins=2)
    check('无待开奖且同房抽满 2 次→允许切房', lv2 is True and '上限' in r2)
    lv3, _ = should_leave_room(pending_count=0, joins=0, elapsed_no_fudai=120, switch_wait=60, max_sw=3, swipe_times=3)
    check('无待开奖达时间阈值但超 session 切房上限→不切', lv3 is False)
    check('poll_pending 内部：临近开奖 <45 秒不开新福袋',
          can_open_candidate_during_pending(30, 45)[0] is False and can_open_candidate_during_pending(120, 45)[0] is True)

    # 13.2 fudai_slot_still_present 双帧复查：第一帧没读到、第二帧读到 → True；两帧都无 → False
    a_sl = FudaiEngine.__new__(FudaiEngine)
    a_sl.device_id = 'offline'
    a_sl.operation = mock.Mock()
    with mock.patch.object(a_sl, '_get_fudai_candidates_by_ocr', side_effect=[[], [{'tap_x': 82, 'x': 82}]]) as m_g:
        ok_first_miss = a_sl.fudai_slot_still_present(82)
    with mock.patch.object(a_sl, '_get_fudai_candidates_by_ocr', side_effect=[[], []]) as m_g2:
        both_miss = a_sl.fudai_slot_still_present(82)
    check('双帧复查：首帧 OCR 漏读、次帧读到图标判仍在（不误判消失）', ok_first_miss is True and m_g.call_count == 2)
    check('双帧复查：连续两帧都读不到才判消失', both_miss is False and m_g2.call_count == 2)

    # 13.3 验证码：图片/人脸不盲点关闭、不点返回，进入只读等待并在人工解完后立即恢复
    a_cap = FudaiEngine.__new__(FudaiEngine)
    a_cap.device_id = 'offline'
    a_cap.operation = mock.Mock()
    a_cap.risk_config = {'captcha_max_swipe_attempts': 1, 'captcha_check_interval_sec': 8, 'captcha_manual_max_wait_sec': 60}
    a_cap._last_ui_error = ''
    statuses = []
    a_cap.publish_ui = lambda run_status=None, force=False: statuses.append(run_status)
    a_cap.in_night_time = lambda: False
    fake_t = [100000.0]
    # 序列：loop读1次(2) -> 循环后读1次(2) -> 等待中读3次(2, False, False)
    with mock.patch.object(a_cap, 'detect_captcha', side_effect=[2, 2, 2, False, False]), \
            mock.patch.object(a_cap, 'solve_slider_captcha') as swipe_m, \
            mock.patch('time.time', side_effect=lambda: fake_t.__setitem__(0, fake_t[0] + 5.0) or fake_t[0]), \
            mock.patch('time.sleep', return_value=None):
        cap_res = a_cap.handle_captcha()
    check('图片验证码不自动滑动、不盲点关闭/返回，人工解完立即恢复',
          cap_res is True and swipe_m.call_count == 0 and a_cap.operation.tap.call_count == 0
          and a_cap.operation.press_back.call_count == 0 and 'captcha' in statuses, (cap_res, statuses))

    # 滑块最多只试 1 次（持续未通过则进只读等待直到超时上限返回 False，不连拖 10 次）
    a_cap2 = FudaiEngine.__new__(FudaiEngine)
    a_cap2.device_id = 'offline'
    a_cap2.operation = mock.Mock()
    a_cap2.risk_config = {'captcha_max_swipe_attempts': 1, 'captcha_check_interval_sec': 8, 'captcha_manual_max_wait_sec': 20}
    a_cap2._last_ui_error = ''
    a_cap2.publish_ui = lambda run_status=None, force=False: None
    a_cap2.in_night_time = lambda: False
    fake_t2 = [200000.0]
    with mock.patch.object(a_cap2, 'detect_captcha', return_value=1), \
            mock.patch.object(a_cap2, 'compare_captcha_tiles', return_value=120), \
            mock.patch.object(a_cap2, 'solve_slider_captcha') as swipe_m2, \
            mock.patch('time.time', side_effect=lambda: fake_t2.__setitem__(0, fake_t2[0] + 5.0) or fake_t2[0]), \
            mock.patch('time.sleep', return_value=None):
        cap_res2 = a_cap2.handle_captcha()
    check('滑块验证最多只尝试 1 次滑动，绝不连拖', swipe_m2.call_count == 1 and cap_res2 is False)

    # 13.4 超级卡“X人成功参与”与“共 X 份”解析（之前 joined_count 一直是 None）
    info_sup_cnt = a_p.parse_fudai_panel_items([
        {'text': '狂欢季超级福袋', 'cx': 540, 'cy': 1015},
        {'text': '时尚包包A001', 'cx': 380, 'cy': 1305},
        {'text': '18人成功参与 / 08:17 后开奖', 'cx': 720, 'cy': 1230},
        {'text': '共 1 份', 'cx': 780, 'cy': 1495},
        {'text': '参与条件', 'cx': 170, 'cy': 1580},
        {'text': '发送评论：测试评论文案', 'cx': 400, 'cy': 1650},
        {'text': '一键发表评论', 'cx': 540, 'cy': 1870},
    ])
    check('超级卡“18人成功参与”与“共 1 份”正确解析且时间仍为 08:17',
          info_sup_cnt.get('joined_count') == 18 and info_sup_cnt.get('prize_count') == 1
          and info_sup_cnt.get('time_text') == '08:17' and info_sup_cnt.get('prize_class') == 'physical',
          (info_sup_cnt.get('joined_count'), info_sup_cnt.get('prize_count'), info_sup_cnt.get('time_text')))

    # 13.5 同主播花钻冷却：本主播冷却期内零点击拒绝；换主播放行；跨天冷却账本保留
    a_hs = FudaiEngine.__new__(FudaiEngine)
    a_hs.device_id = 'offline'
    a_hs.operation = mock.Mock()
    a_hs.risk_config = {'fanclub_daily_coin_limit': 20, 'fanclub_host_cooldown_days': 7}
    a_hs._fanclub_coin_spent_count = 0
    a_hs._fanclub_draw_spent = 0
    a_hs.runtime_state = {'date': a_hs._today_str(), 'daily_join_count': 0, 'fanclub_coin_spent': 0,
                          'fanclub_host_spend': {}}
    a_hs.runtime_state_path = os.path.join(data_dir, 'host_spend_test.json')
    a_hs.save_runtime_state = lambda: None
    a_hs.current_room = {'key': 'name:主播甲', 'name': '主播甲'}
    a_hs.inc_fanclub_coin_spent()  # 模拟在主播甲花过 1 钻
    a_hs._fanclub_draw_spent = 0   # 换个新福袋槽位再试
    r_cd_a = a_hs.handle_fanclub_join_click(540, 1862)
    cd_left_a = a_hs.fanclub_host_cooldown_left()
    a_hs.current_room = {'key': 'name:主播乙', 'name': '主播乙'}
    cd_left_b = a_hs.fanclub_host_cooldown_left()
    # 跨天触发 _ensure_state_today
    a_hs.runtime_state['date'] = '2000-01-01'
    a_hs._ensure_state_today()
    a_hs.current_room = {'key': 'name:主播甲', 'name': '主播甲'}
    cd_after_day = a_hs.fanclub_host_cooldown_left()
    check('同一主播花过 1 钻后进入冷却且零点击拦截',
          r_cd_a is False and cd_left_a > 6 * 86400 and a_hs.operation.tap.call_count == 0)
    check('换另一个主播冷却为 0 且跨天后主播冷却账本仍保留',
          cd_left_b == 0 and cd_after_day > 0)

    # 13.6 奖品名 OCR 一字噪声合并（真机 警/餐 重复登记 bug 回归）
    from runtime_store import prizes_similar
    check('奖品 OCR 一字噪声判为同一福袋（降温预警 vs 降温预餐）',
          same_fudai_identity({'room_key': 'name:msbeast野兽小姐', 'type': 'super', 'prize': '降温预警 MSBEAST', 'draw_ts': 100.0},
                              {'room_key': 'name:msbeast野兽小姐', 'type': 'super', 'prize': '降温预餐 MSBEAST', 'draw_ts': 100.2}) is True)
    check('数字不同的钻石档位绝不合并（总30钻 vs 总50钻）', prizes_similar('总30钻石', '总50钻石') is False)
    check('短奖品名不同不合并（红米手机 vs 另一个奖品）', prizes_similar('红米手机', '另一个奖品') is False)
    check('奖品名包含关系可合并（总100钻石 vs 总100钻石10个福袋）', prizes_similar('总100钻石', '总100钻石10个福袋') is True)
    check('数字不同的包含子串不合并（50钻石 vs 总150钻石）', prizes_similar('50钻石', '总150钻石') is False)
    check('数字不同的包含子串不合并（10钻石 vs 总110钻石）', prizes_similar('10钻石', '总110钻石') is False)

    # 13.7 精选/短剧页顶部“直播”标签位置随页面变化：必须用 OCR 真实中心点击，不能写死 (250,137)
    a_tab = FudaiEngine.__new__(FudaiEngine)
    a_tab.device_id = 'offline'
    a_tab.resolution_ratio_x, a_tab.resolution_ratio_y = 1080, 2160
    a_tab.operation = mock.Mock()
    a_tab.operation.ocr_region.side_effect = ['短剧 精选 经验 热点 直播 团购', '直播中 带货中', '直播间画面']
    a_tab.check_in_live_room = mock.Mock(return_value=True)
    with mock.patch.object(a_tab, 'find_ocr_text_boxes', return_value=[
            {'text': '短剧', 'cx': 170, 'cy': 137}, {'text': '直播', 'cx': 710, 'cy': 137}, {'text': '团购', 'cx': 840, 'cy': 137}]):
        ok_tab = a_tab.try_enter_live_from_live_tab()
    first_click = a_tab.operation.tap.call_args_list[0] if a_tab.operation.tap.call_args_list else None
    check('精选页点顶部“直播”标签使用 OCR 真实坐标 (710,137) 而非写死的 (250,137)',
          ok_tab is True and first_click is not None and first_click.args[1] == 710 and first_click.args[2] == 137,
          first_click.args if first_click else None)
    a_tab2 = FudaiEngine.__new__(FudaiEngine)
    a_tab2.device_id = 'offline'
    a_tab2.resolution_ratio_x, a_tab2.resolution_ratio_y = 1080, 2160
    a_tab2.operation = mock.Mock()
    a_tab2.operation.ocr_region.side_effect = ['关注 推荐 直播', '直播中', '直播间画面']
    a_tab2.check_in_live_room = mock.Mock(return_value=True)
    with mock.patch.object(a_tab2, 'find_ocr_text_boxes', side_effect=RuntimeError('ocr fail')):
        ok_tab2 = a_tab2.try_enter_live_from_live_tab()
    fb_click = a_tab2.operation.tap.call_args_list[0] if a_tab2.operation.tap.call_args_list else None
    check('标签 OCR 失败时回退旧首页坐标 (250,137) 仍可进直播频道',
          ok_tab2 is True and fb_click is not None and fb_click.args[1] == 250 and fb_click.args[2] == 137,
          fb_click.args if fb_click else None)

    # 13.7b 首页“关注”上方悬浮红色“直播”角标时，多个“直播”候选中优先与同排其它标签同一行的那一个（不点角标）
    a_tab3 = FudaiEngine.__new__(FudaiEngine)
    a_tab3.device_id = 'offline'
    a_tab3.resolution_ratio_x, a_tab3.resolution_ratio_y = 1080, 2160
    a_tab3.operation = mock.Mock()
    a_tab3.operation.ocr_region.side_effect = ['直播 团购 某城市 关注 商城 推荐', '直播中 带货中', '直播间画面']
    a_tab3.check_in_live_room = mock.Mock(return_value=True)
    with mock.patch.object(a_tab3, 'find_ocr_text_boxes', return_value=[
            {'text': '直播', 'cx': 656, 'cy': 114, 'x1': 620, 'y1': 102, 'x2': 692, 'y2': 126},
            {'text': '直播', 'cx': 241, 'cy': 141, 'x1': 205, 'y1': 125, 'x2': 277, 'y2': 157},
            {'text': '团购', 'cx': 340, 'cy': 141, 'x1': 304, 'y1': 125, 'x2': 376, 'y2': 157},
            {'text': '关注', 'cx': 650, 'cy': 141, 'x1': 614, 'y1': 125, 'x2': 686, 'y2': 157},
            {'text': '推荐', 'cx': 850, 'cy': 141, 'x1': 814, 'y1': 125, 'x2': 886, 'y2': 157}]):
        ok_tab3 = a_tab3.try_enter_live_from_live_tab()
    click3 = a_tab3.operation.tap.call_args_list[0] if a_tab3.operation.tap.call_args_list else None
    check('首页含“直播”角标(656,114)与“直播”标签(241,141)时，优先点同一行标签 (241,141)',
          ok_tab3 is True and click3 is not None and click3.args[1] == 241 and click3.args[2] == 141,
          click3.args if click3 else None)

    a_tab4 = FudaiEngine.__new__(FudaiEngine)
    a_tab4.device_id = 'offline'
    a_tab4.resolution_ratio_x, a_tab4.resolution_ratio_y = 1080, 2160
    a_tab4.operation = mock.Mock()
    a_tab4.operation.ocr_region.side_effect = ['直播 关注 推荐', '直播中', '直播间画面']
    a_tab4.check_in_live_room = mock.Mock(return_value=True)
    with mock.patch.object(a_tab4, 'find_ocr_text_boxes', return_value=[
            {'text': '直播', 'cx': 656, 'cy': 114, 'x1': 620, 'y1': 102, 'x2': 692, 'y2': 126},
            {'text': '直播', 'cx': 241, 'cy': 141, 'x1': 205, 'y1': 125, 'x2': 277, 'y2': 157}]):
        ok_tab4 = a_tab4.try_enter_live_from_live_tab()
    click4 = a_tab4.operation.tap.call_args_list[0] if a_tab4.operation.tap.call_args_list else None
    check('仅有“直播”角标与标签两个候选（无其它同行参照）时，仍选靠下的标签行 (241,141)',
          ok_tab4 is True and click4 is not None and click4.args[1] == 241 and click4.args[2] == 141,
          click4.args if click4 else None)

    a_tab5 = FudaiEngine.__new__(FudaiEngine)
    a_tab5.profile = DEVICE_PROFILE
    same_row_hit = a_tab5._select_live_tab_box([
        {'text': '直播中', 'cx': 500, 'cy': 114, 'x1': 470, 'y1': 102, 'x2': 530, 'y2': 126},
        {'text': '直播', 'cx': 241, 'cy': 141, 'x1': 205, 'y1': 125, 'x2': 277, 'y2': 157},
        {'text': '团购', 'cx': 340, 'cy': 141, 'x1': 304, 'y1': 125, 'x2': 376, 'y2': 157},
    ])
    check('_select_live_tab_box：同排标签行优先于其它行的“直播中”/角标',
          same_row_hit is not None and same_row_hit.get('cx') == 241 and same_row_hit.get('cy') == 141,
          same_row_hit)

    # ---------- 14) 新 C：配置显式写 0 生效（不再被 or 默认吃掉）+ 配置补齐/一致性 ----------
    a0 = mk_policy_api()
    a0.risk_config.update({'max_watch_task_minutes': 0, 'watch_time_buffer_sec': 0, 'min_diamond_pool_total': 0,
                           'physical_max_remaining_sec': 0})
    info_w0 = {'prize_class': 'physical', 'prize_raw': '耳机0元带走', 'watch_unmet': True, 'watch_minutes': 5, 'watch_remaining_sec': 300}
    check('max_watch_task_minutes=0 生效：任何看播任务都被跳过（不再被 or 10 吃掉）',
          a0.evaluate_prize_policy(info_w0, 'normal', 400)[0] == 'skip')
    info_phys0 = {'prize_class': 'physical', 'prize_raw': '红米手机', 'watch_unmet': False}
    check('physical_max_remaining_sec=0 生效：不限锁房时长（cap>0 判断可达）',
          a0.evaluate_prize_policy(info_phys0, 'normal', 2000)[0] == 'ok')
    a0b = mk_policy_api()
    a0b.risk_config.update({'watch_time_buffer_sec': 0, 'min_diamond_pool_total': 0})
    check('watch_time_buffer_sec=0 生效：剩余 300s 刚好够 300s 看播即放行（不再额外要 45s 缓冲）',
          a0b.evaluate_prize_policy(info_w0, 'normal', 300)[0] == 'ok')
    check('min_diamond_pool_total=0 生效：总 5 钻石包也放行',
          a0b.evaluate_prize_policy({'prize_class': 'diamond', 'prize_raw': '总5钻石', 'total_diamonds': 5, 'prize_count': 1}, 'normal', 60)[0] == 'ok')

    api_lim = FudaiEngine.__new__(FudaiEngine)
    api_lim.risk_config = {'daily_join_limit': 0}
    api_lim.runtime_state = {'date': api_lim._today_str(), 'daily_join_count': 99}
    check('daily_join_limit=0 生效：已参与 99 次仍允许（0=不限，不再被 or 20 吃掉）', api_lim.can_join_today() is True)

    api_fast = FudaiEngine.__new__(FudaiEngine)
    api_fast.risk_config = {'fast_register_before_draw_sec': 0}
    api_fast._attend_action_sent = False
    api_fast._attend_already_participated = False
    api_fast._attend_status = 'unknown'
    api_fast._participation_evidence = ''
    api_fast._expected_comment = ''
    api_fast.run_fudai_participation = lambda ls=None: (setattr(api_fast, '_attend_action_sent', True), True)[1]
    verify_calls = []
    api_fast.verify_participation = lambda legacy=None: (verify_calls.append(1), 'joined')[1]
    api_fast.join_bag(100)
    check('fast_register_before_draw_sec=0 生效：短倒计时也不跳过核验（阈值 0 不再被 or 150 吃掉）',
          len(verify_calls) == 1 and api_fast._attend_status == 'joined', (verify_calls, api_fast._attend_status))

    api_pos = FudaiEngine.__new__(FudaiEngine)
    api_pos.risk_config = {'ocr_timeout_seconds': 0, 'device_retry_interval_sec': -5, 'max_countdown_sec': 0}
    check('_risk_pos：0/负数回退默认值，正数保留；_risk 保留 0',
          api_pos._risk_pos('ocr_timeout_seconds', 25) == 25 and api_pos._risk_pos('device_retry_interval_sec', 30) == 30
          and api_pos._risk_pos('max_countdown_sec', 3600) == 3600 and api_pos._risk('max_countdown_sec', 3600) == 0)

    import json as _json
    from fudai_engine import RISK_DEFAULTS as _RD
    _cfg = _json.load(open(os.path.join(TEST_DIR, 'config.json'), encoding='utf-8'))['risk_control']
    check('config.json 与 RISK_DEFAULTS 键完全一致，fast_register 已入配置、watch_allowed 已清理',
          set(_cfg) == set(_RD) and 'fast_register_before_draw_sec' in _RD and float(_cfg['fast_register_before_draw_sec']) == 150
          and 'watch_allowed' not in _RD)

    # ---------- 15) 新 D：ADB 调用层统一封装（mock subprocess.run，不连真机） ----------
    from device_ops import AdbDevice as _uops
    op_adb = _uops(data_dir=data_dir)

    def _fake_cp(returncode=0, stdout=b''):
        return subprocess.CompletedProcess(args=['adb'], returncode=returncode, stdout=stdout, stderr=b'')

    calls = []

    def _rec_run(cmd, **kw):
        calls.append((cmd, kw))
        return _fake_cp(0)

    with mock.patch.object(subprocess, 'run', side_effect=_rec_run):
        ok_click = op_adb.tap('dev1', 100, 200, action='general')
    cmd0, kw0 = calls[-1]
    check('click 走 subprocess list 参数（非 os.system/shell）且带超时',
          ok_click is True and cmd0[:8] == ['adb', '-s', 'dev1', 'shell', 'input', 'tap', '100', '200']
          and kw0.get('timeout') == 10 and 'shell' not in kw0, (cmd0, kw0))

    with mock.patch.object(subprocess, 'run', return_value=_fake_cp(1, b'boom')):
        ok_fail = op_adb.tap('dev1', 100, 200)
    check('click 按 adb 返回码返回 False（失败不再被悄悄忽略）', ok_fail is False)

    with mock.patch.object(subprocess, 'run', side_effect=subprocess.TimeoutExpired(cmd='adb', timeout=10)):
        ok_to = op_adb.tap('dev1', 100, 200)
        back_to = op_adb.press_back('dev1')
    check('adb 超时/_adb 异常不抛出且返回 False', ok_to is False and back_to is False)

    calls.clear()
    with mock.patch.object(subprocess, 'run', side_effect=_rec_run):
        op_adb.swipe_gesture('dev1', 1, 2, 3, 4, 300)
        op_adb.press_back('dev1')
        op_adb.press_enter('dev1')
        txt_ok = op_adb.type_text('dev1', "hi there';x")
    check('swipe_gesture/press_back/press_enter/type_text 均为 list 参数 + 超时',
          calls[0][0][:8] == ['adb', '-s', 'dev1', 'shell', 'input', 'swipe', '1', '2'] and calls[0][1].get('timeout') == 10
          and calls[1][0][-1] == '4' and calls[2][0][-1] == '66' and all(c[1].get('timeout') for c in calls),
          [c[0] for c in calls])
    check('type_text 危险字符被剔除、空格转 %s', txt_ok is True and calls[3][0][-1] == 'hi%stherex', calls[3][0])

    with mock.patch.object(subprocess, 'run', return_value=_fake_cp(0, b'List of devices attached\r\nabc12345\tdevice\r\n')):
        dev1 = op_adb.connect_device()
    check('connect_device 单设备返回序列号', dev1 == 'abc12345', dev1)
    with mock.patch.object(subprocess, 'run', return_value=_fake_cp(0, b'List of devices attached\r\nemulator-5554\tdevice\r\nxxx\tunauthorized\r\n')):
        dev_emu = op_adb.connect_device()
    check('connect_device 支持带连字符的 emulator-5554 且跳过 unauthorized', dev_emu == 'emulator-5554', dev_emu)
    multi_out = b'List of devices attached\r\nabc12345\tdevice\r\nxyz98765\tdevice\r\n'
    with mock.patch.object(subprocess, 'run', return_value=_fake_cp(0, multi_out)), \
            mock.patch('sys.stdin') as _fake_stdin, \
            mock.patch.dict(os.environ, {'DOUYIN_DEVICE_ID': 'xyz98765'}):
        _fake_stdin.isatty.return_value = False
        dev_env = op_adb.connect_device()
        os.environ.pop('DOUYIN_DEVICE_ID', None)
        dev_multi_noninteractive = op_adb.connect_device()
        os.environ['DOUYIN_DEVICE_ID'] = 'nope'
        dev_multi_bad_env = op_adb.connect_device()
    check('多设备安全策略：DOUYIN_DEVICE_ID 优先；非交互/环境变量不匹配时返回 False 不盲选',
          dev_env == 'xyz98765' and dev_multi_noninteractive is False and dev_multi_bad_env is False,
          (dev_env, dev_multi_noninteractive, dev_multi_bad_env))

    with mock.patch.object(subprocess, 'run', return_value=_fake_cp(0, b'Physical size: 1080x2160\r\n')):
        res_ok = op_adb.screen_size('dev1')
    with mock.patch.object(subprocess, 'run', return_value=_fake_cp(0, b'package:com.ss.android.ugc.aweme\r\npackage:com.other\r\n')):
        pkg_ok = op_adb.resolve_package('dev1')
    check('分辨率/包名解析走 _adb（无 findstr、无 shell）', res_ok == (1080, 2160) and pkg_ok == 'com.ss.android.ugc.aweme', (res_ok, pkg_ok))

    api_clk = FudaiEngine.__new__(FudaiEngine)
    api_clk.device_id = 'offline'
    api_clk.risk_config = {}
    api_clk.operation = mock.Mock()
    api_clk.operation.tap = mock.Mock(return_value=False)
    api_clk.find_ocr_text_boxes = mock.Mock(return_value=[])
    api_clk.save_fail_snapshot = lambda reason: None
    clk_res = api_clk.safe_click_point(540, 1234, action='close_result', context='adb_click_fail')
    check('safe_click_point 跟随 adb 点击结果：点击返回 False 时同样返回 False', clk_res is False)

    _uops_src = open(os.path.join(TEST_DIR, 'device_ops.py'), encoding='utf-8').read()
    check('device_ops.py 不再出现 os.system / shell=True / findstr / Popen',
          'os.system' not in _uops_src and 'shell=True' not in _uops_src and 'findstr' not in _uops_src and 'Popen' not in _uops_src)

    # ---------- 16) 原 6：开奖结果宽区锚点兜底（小裁剪没读到时才触发） ----------
    def _mk_result_api(boxes):
        a = FudaiEngine.__new__(FudaiEngine)
        a.device_id = 'offline'
        a.profile = DEVICE_PROFILE
        a.resolution_ratio_y = 2160
        a.super_fudai = False
        a.tuangou_fudai = False
        a._last_result_title_text = ''
        a._last_result_ocr_text = ''
        a.operation = mock.Mock()
        a.operation.capture_screen = mock.Mock(return_value=True)
        a.operation.crop_region = mock.Mock(return_value=True)
        a.operation.ocr_region = mock.Mock(return_value='')
        a.find_ocr_text_boxes = mock.Mock(return_value=boxes)
        return a

    a_wr1 = _mk_result_api([{'text': '未中奖，好运在路上', 'cx': 540, 'cy': 480}])
    wr1 = a_wr1.read_draw_result()
    check('共有裁剪读不到时宽区锚点兜底：居中“未中奖”框→new_no_award，扫描区来自 safe_click_scan_crop',
          wr1 == 'new_no_award' and a_wr1._last_result_title_text.startswith('未中奖')
          and a_wr1.find_ocr_text_boxes.call_args.args[0] == DEVICE_PROFILE['safe_click_scan_crop'],
          (wr1, a_wr1.find_ocr_text_boxes.call_args))
    a_wr2 = _mk_result_api([{'text': '恭喜获得 0.8 元现金', 'cx': 540, 'cy': 570}])
    check('宽区兜底：居中“恭喜获得”框→win_dialog', a_wr2.read_draw_result() == 'win_dialog')
    a_wr3 = _mk_result_api([{'text': '恭喜抽中福袋', 'cx': 500, 'cy': 900}])
    check('宽区兜底：居中“恭喜抽中福袋”框→tuangou_win', a_wr3.read_draw_result() == 'tuangou_win')
    a_wr4 = _mk_result_api([{'text': '恭喜获得大奖', 'cx': 80, 'cy': 470}])
    check('宽区兜底不误报：靠边（cx=80）的“恭喜获得”框直接忽略', a_wr4.read_draw_result() is False)
    a_wr5 = _mk_result_api([{'text': '未中奖，好运在路上', 'cx': 540, 'cy': 480}])
    a_wr5._wide_result_scan_enabled = False
    check('宽区兜底开关：_wide_result_scan_enabled=False 时（开奖前窗口）不扫大区、直接 False',
          a_wr5.read_draw_result() is False and not a_wr5.find_ocr_text_boxes.called)

    # ---------- 17) 实盘发现修复：房间名识别过滤顶部活动 Logo/本场点赞/带货总榜；跨房名重复待开奖兜底 ----------
    from PIL import Image as _PILImage
    a_room = FudaiEngine.__new__(FudaiEngine)
    a_room.device_id = 'offline'
    a_room.profile = DEVICE_PROFILE
    a_room.current_room = {}
    a_room._room_session_id = 'sid-room-test'
    with tempfile.TemporaryDirectory() as _tmp_room:
        os.makedirs(os.path.join(_tmp_room, 'pic'), exist_ok=True)
        _PILImage.new('RGB', (1080, 2160), (10, 10, 10)).save(os.path.join(_tmp_room, 'pic', 'screenshot.png'))
        a_room.data_dir = _tmp_room

        def _poly(x, y, w=240, h=46):
            return [[x, y], [x + w, y], [x + w, y + h], [x, y + h]]

        a_room.operation = mock.Mock()
        a_room.operation.ocr = mock.Mock()
        a_room.operation.ocr.ocr = mock.Mock(return_value=[[
            [_poly(122, 108), ('直播间C…', 0.99)],
            [_poly(130, 156), ('1.8万本场点赞', 0.99)],
            [_poly(405, 68, 110, 80), ('品牌标C', 0.99)],
            [_poly(45, 190, 110, 34), ('带货总榜', 0.99)],
        ]])
        a_room.refresh_room_identity()
        check('房间名识别：过滤顶部活动 Logo(左侧>380)/本场点赞/带货总榜，取左侧真实房名并去掉省略号',
              a_room.current_room.get('name') == '直播间C' and a_room.current_room.get('key') == 'name:直播间c',
              a_room.current_room)
    check('same_fudai_prize_timing：同类型+相似奖品+开奖时间接近→True（不看房间名）；类型/时间不同→False',
          same_fudai_prize_timing({'type': 'super', 'prize': '保温杯高颜值大容量便携咖啡杯', 'draw_ts': 1000.0},
                                  {'type': 'super', 'prize': '保温杯高颜值大容量便携咖啡杯', 'draw_ts': 1002.0}) is True
          and same_fudai_prize_timing({'type': 'super', 'prize': '保温杯高颜值大容量便携咖啡杯', 'draw_ts': 1000.0},
                                      {'type': 'normal', 'prize': '保温杯高颜值大容量便携咖啡杯', 'draw_ts': 1002.0}) is False
          and same_fudai_prize_timing({'type': 'super', 'prize': '保温杯高颜值大容量便携咖啡杯', 'draw_ts': 1000.0},
                                      {'type': 'super', 'prize': '保温杯高颜值大容量便携咖啡杯', 'draw_ts': 1120.0}) is False)

    check('回归不修改正式状态文件', official_hashes() == before)
    print('\nRESULT:', 'ALL PASS' if not fails else '%d FAILED: %s' % (len(fails), fails))
    return 1 if fails else 0


if __name__ == '__main__':
    mp.freeze_support()
    sys.exit(main())
