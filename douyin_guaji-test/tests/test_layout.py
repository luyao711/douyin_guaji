# -*- coding: utf-8 -*-
"""多分辨率布局解析与屏幕参数读取的离线回归（无 ADB / 无真机 / 不写正式状态）。

覆盖：
  1) 1080×2160 参考预设与历史像素逐像素一致；
  2) 720p/1080p/1.5K/2K 与 16:9/18:9/19.5:9/20:9 下锚点公式：全部点位/裁剪框在屏内、
     底部元素贴底、居中元素水平居中、安全扫描区覆盖全部关闭点；
  3) 密度/系统栏缺失时的回退；
  4) device_ops.screen_metrics() 对 wm size / wm density / navigation_mode / dumpsys 的解析与回退；
  5) FudaiScheduler.initialize() 不再硬拒绝非 1080×2160，而是解析布局。
"""
import json
import os
import sys
import tempfile
from unittest import mock

from PIL import Image as PILImage

TEST_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, TEST_DIR)

import layout_profile as lp  # noqa: E402
from layout_profile import reference_profile, resolve_profile, describe_layout  # noqa: E402
from device_ops import AdbDevice  # noqa: E402
from fudai_engine import DEVICE_PROFILE, FudaiEngine  # noqa: E402
from fudai_scheduler import FudaiScheduler  # noqa: E402
from runtime_store import DrawStateStore, UiStatePublisher  # noqa: E402

fails = []


def check(name, condition, detail=''):
    print(('OK   ' if condition else 'FAIL ') + name + ((' | ' + str(detail)) if detail else ''))
    if not condition:
        fails.append(name)


class _Result(object):
    def __init__(self, stdout):
        self.stdout = stdout
        self.stderr = b''
        self.returncode = 0


def _fake_adb_factory(table):
    def _fake(self, *args, timeout=10):
        key = ' '.join(str(a) for a in args)
        if key not in table:
            return None
        return _Result(table[key])
    return _fake


def main():
    # ---------- 1) 参考机 1080×2160 预设与历史像素逐像素一致 ----------
    ref = resolve_profile({'width': 1080, 'height': 2160, 'density': 440, 'status_bar_h': 0, 'nav_bar_h': 0})
    check('1080×2160 走已验证预设', ref['layout_source'] == 'preset' and ref['resolution'] == (1080, 2160))
    expect_ref = {
        'safe_click_scan_crop': (0, 260, 1080, 1700),
        'icon_label_strip_crop': (25, 275, 565, 430),
        'normal_button_crop': (306, 1827, 780, 1917),
        'panel_parse_crop': (40, 540, 1040, 1995),
        'draw_title_crop': (140, 420, 940, 545),
        'room_identity_crop': (0, 60, 700, 220),
        'normal_win_close_point': (540, 1515),
        'fudai_default_button_point': (540, 1862),
        'icon_tap_y': 335,
        'fanclub_card_tap_dy': -110,
        'room_switch_swipe': (540, 1400, 540, 700),
        'robot_verification_crop': (143, 795, 936, 1242),
        'captcha_prompt_crop': (130, 711, 680, 783),
        'captcha_face_crop': (340, 1273, 700, 1366),
        'order_confirm_crop': (370, 108, 700, 198),
    }
    bad_ref = {k: (ref.get(k), v) for k, v in expect_ref.items() if ref.get(k) != v}
    check('参考预设与历史像素一致（含 4 个收口的新裁剪键）', not bad_ref, bad_ref)
    check('DEVICE_PROFILE 导出与参考预设一致', DEVICE_PROFILE.get('safe_click_scan_crop') == (0, 260, 1080, 1700)
          and DEVICE_PROFILE.get('resolution') == (1080, 2160))
    check('1080×2160 且密度缺失/常见密度仍走预设',
          resolve_profile({'width': 1080, 'height': 2160})['layout_source'] == 'preset'
          and resolve_profile({'width': 1080, 'height': 2160, 'density': 420})['layout_source'] == 'preset')
    check('1080×2160 但密度被明显改大时改用公式',
          resolve_profile({'width': 1080, 'height': 2160, 'density': 520})['layout_source'] == 'formula')

    # ---------- 2) 多分辨率锚点公式 ----------
    cases = [
        ('720x1280 16:9', {'width': 720, 'height': 1280, 'density': 320, 'status_bar_h': 24, 'nav_bar_h': 48}),
        ('1080x1920 16:9', {'width': 1080, 'height': 1920, 'density': 420, 'status_bar_h': 54, 'nav_bar_h': 0}),
        ('1080x2340 19.5:9', {'width': 1080, 'height': 2340, 'density': 440, 'status_bar_h': 0, 'nav_bar_h': 0}),
        ('1080x2400 20:9', {'width': 1080, 'height': 2400, 'density': 440, 'status_bar_h': 0, 'nav_bar_h': 0}),
        ('1220x2712 20:9 1.5K', {'width': 1220, 'height': 2712, 'density': 480, 'status_bar_h': 0, 'nav_bar_h': 84}),
        ('1440x3200 20:9 2K', {'width': 1440, 'height': 3200, 'density': 560, 'status_bar_h': 0, 'nav_bar_h': 0}),
    ]
    close_point_keys = (
        'red_packet_close_point', 'centered_card_close_point', 'tuangou_win_close_point', 'super_win_close_point',
        'normal_win_close_point', 'super_no_award_ok_point', 'no_award_x_close_point', 'overlay_result_x_point',
        'overlay_result_ok_point', 'close_panel_retry_point', 'panel_outside_close_point',
    )
    for name, metrics in cases:
        width, height = metrics['width'], metrics['height']
        nav_h = metrics.get('nav_bar_h') or 0
        status_h = metrics.get('status_bar_h') or 0
        scale = metrics['density'] / 160.0
        prof = resolve_profile(metrics)
        check(name + ' 来源为锚点公式', prof['layout_source'] == 'formula' and prof['resolution'] == (width, height))

        rect_keys = [k for k, v in prof.items()
                     if isinstance(v, tuple) and len(v) == 4 and k not in ('room_switch_swipe', 'resolution')]
        bad_rect = []
        for key in rect_keys:
            x1, y1, x2, y2 = prof[key]
            if not (0 <= x1 < x2 <= width and 0 <= y1 < y2 <= height):
                bad_rect.append((key, prof[key]))
        check(name + ' 所有裁剪框在屏内', not bad_rect, bad_rect[:3])

        point_keys = [k for k, v in prof.items()
                      if isinstance(v, tuple) and len(v) == 2 and k not in ('resolution', 'avatar_sig_size')]
        bad_point = [k for k in point_keys if not (0 <= prof[k][0] < width and 0 <= prof[k][1] < height)]
        check(name + ' 所有点位在屏内', not bad_point, bad_point[:3])

        # 底部元素：距屏幕底（扣除导航栏）的 dp 距离恒定
        expect_gap = (2160 - 1917) / 2.75 * scale
        actual_gap = height - nav_h - prof['normal_button_crop'][3]
        check(name + ' 底部按钮贴底自适应', abs(actual_gap - expect_gap) <= 2.0, (round(actual_gap, 1), round(expect_gap, 1)))

        # 居中元素：水平中心与屏幕中心一致
        cx = (prof['draw_title_crop'][0] + prof['draw_title_crop'][2]) / 2.0
        check(name + ' 居中裁剪水平居中', abs(cx - width / 2.0) <= 2.0, (round(cx, 1), width / 2.0))

        # 安全扫描区：全宽、避开状态栏与导航栏，覆盖全部关闭点
        sx1, sy1, sx2, sy2 = prof['safe_click_scan_crop']
        covers = all(sy1 <= prof[k][1] <= sy2 and sx1 <= prof[k][0] <= sx2 for k in close_point_keys)
        check(name + ' 安全扫描区覆盖全部关闭点并避开系统栏',
              sx1 == 0 and sx2 == width and covers and sy1 >= status_h and sy2 <= height - nav_h,
              prof['safe_click_scan_crop'])

    # ---------- 3) 回退 ----------
    fb = resolve_profile({'width': 1080, 'height': 2400})
    check('密度/系统栏缺失时仍可解析且不越界',
          fb['layout_source'] == 'formula' and fb['resolution'] == (1080, 2400)
          and 0 <= fb['safe_click_scan_crop'][1] < fb['safe_click_scan_crop'][3] <= 2400)
    fb2 = resolve_profile({'physical_size': (1080, 2400), 'override_size': (1080, 2340), 'override_density': 480})
    check('metrics 只给 physical/override 字段也能解析', fb2['resolution'] == (1080, 2340) and fb2['layout_source'] == 'formula')
    desc = describe_layout({'width': 1080, 'height': 2160, 'density': 440, 'nav_mode': 2}, ref)
    check('布局摘要含分辨率/密度/导航/来源',
          '1080x2160' in desc and '440dpi' in desc and '手势导航' in desc and '预设布局' in desc, desc)

    # ---------- 4) device_ops.screen_metrics 解析 ----------
    dumpsys = (
        '  mStableInsets=Insets{left=0, top=0, right=0, bottom=126}\n'
        '  InsetsSource: type=statusBars frame=[0,0][1080,84]\n'
        '  InsetsSource: type=navigationBars frame=[0,2136][1080,2340]\n'
    )
    table = {
        '-s dev1 shell wm size': b'Physical size: 1080x2400\r\nOverride size: 1080x2340\r\n',
        '-s dev1 shell wm density': b'Physical density: 440\r\nOverride density: 480\r\n',
        '-s dev1 shell settings get secure navigation_mode': b'2\r\n',
        '-s dev1 shell dumpsys window displays': dumpsys.encode('utf-8'),
    }
    op = AdbDevice(data_dir=TEST_DIR)
    op._adb = _fake_adb_factory(table).__get__(op, AdbDevice)
    m = op.screen_metrics('dev1')
    check('screen_metrics：Override 分辨率/密度优先',
          m['width'] == 1080 and m['height'] == 2340 and m['physical_size'] == (1080, 2400)
          and m['override_size'] == (1080, 2340) and m['density'] == 480
          and m['physical_density'] == 440 and m['override_density'] == 480, m)
    check('screen_metrics：导航模式与系统栏高度', m['nav_mode'] == 2 and m['status_bar_h'] == 84 and m['nav_bar_h'] == 204, m)

    # 密度回退 getprop；旧版 dumpsys 只给 mStableInsets
    table2 = {
        '-s dev2 shell wm size': b'Physical size: 1080x2400\r\n',
        '-s dev2 shell wm density': b'',
        '-s dev2 shell getprop ro.sf.lcd_density': b'420\r\n',
        '-s dev2 shell dumpsys window displays': b'  mStableInsets=Insets{left=0, top=0, right=0, bottom=126}\n',
    }
    op2 = AdbDevice(data_dir=TEST_DIR)
    op2._adb = _fake_adb_factory(table2).__get__(op2, AdbDevice)
    m2 = op2.screen_metrics('dev2')
    check('screen_metrics：密度回退 getprop、insets 回退 mStableInsets',
          m2['width'] == 1080 and m2['height'] == 2400 and m2['density'] == 420
          and m2['nav_bar_h'] == 126 and m2['nav_mode'] is None, m2)

    # 全部 adb 失败时返回空指标不抛异常
    op3 = AdbDevice(data_dir=TEST_DIR)
    op3._adb = _fake_adb_factory({}).__get__(op3, AdbDevice)
    m3 = op3.screen_metrics('dev3')
    check('screen_metrics：adb 全失败不抛异常', m3['width'] is None and m3['density'] is None)
    check('screen_size 优先 Override size', op.screen_size('dev1') == (1080, 2340))

    # ---------- 5) 接入主控/调度 ----------
    app = FudaiEngine.__new__(FudaiEngine)
    app.profile = DEVICE_PROFILE
    prof2 = app.apply_screen_metrics({'width': 1080, 'height': 2400, 'density': 440, 'nav_mode': 2,
                                      'status_bar_h': 0, 'nav_bar_h': 0})
    check('apply_screen_metrics 更新 profile/比例/布局信息',
          app.profile is prof2 and (app.resolution_ratio_x, app.resolution_ratio_y) == (1080, 2400)
          and app.layout_info.get('source') == 'formula' and app.layout_info.get('resolution') == (1080, 2400),
          app.layout_info)

    app2 = FudaiEngine.__new__(FudaiEngine)
    app2.draw_store = mock.Mock(pending=[])
    app2.operation = mock.Mock()
    app2.operation.screen_metrics = mock.Mock(return_value={
        'width': 1220, 'height': 2712, 'density': 480, 'nav_mode': 2, 'status_bar_h': 0, 'nav_bar_h': 84})
    app2.load_runtime_state = mock.Mock()
    sched = FudaiScheduler(app2)
    stats = sched.initialize('devX')
    check('FudaiScheduler.initialize 支持非 1080×2160 并解析布局',
          app2.device_id == 'devX' and app2.profile.get('resolution') == (1220, 2712)
          and app2.operation.screen_metrics.called and stats.get('wait_times') == 0
          and app2.load_runtime_state.called,
          app2.profile.get('resolution'))

    # ---------- 6) 进入直播间后的 OCR 锚点自检与自动标定（device_profiles.json） ----------
    check('参考预设含锚点参考值与图标标签偏移',
          ref.get('anchor_header_y') == 179 and ref.get('anchor_header_alt_y') == 252
          and ref.get('anchor_input_bar_y') == 1958
          and ref.get('icon_label_tap_dy') == -60 and ref.get('result_dialog_ocr_crop') == (90, 420, 990, 1700),
          (ref.get('anchor_header_y'), ref.get('anchor_header_alt_y'), ref.get('anchor_input_bar_y'), ref.get('icon_label_tap_dy')))
    f2400 = resolve_profile({'width': 1080, 'height': 2400, 'density': 440, 'status_bar_h': 0, 'nav_bar_h': 0})
    check('公式布局的顶部/底部锚点按锚点公式换算',
          f2400.get('anchor_header_y') == 179 and f2400.get('anchor_header_alt_y') == 252
          and f2400.get('anchor_input_bar_y') == 2198
          and f2400.get('icon_label_tap_dy') == -60,
          (f2400.get('anchor_header_y'), f2400.get('anchor_header_alt_y'), f2400.get('anchor_input_bar_y'), f2400.get('icon_label_tap_dy')))
    f720 = resolve_profile({'width': 720, 'height': 1280, 'density': 320, 'status_bar_h': 24, 'nav_bar_h': 48})
    check('720p 锚点按状态栏/导航栏/密度换算',
          abs(f720['anchor_header_y'] - (24 + 179 / 2.75 * 2.0)) <= 1
          and abs(f720['anchor_input_bar_y'] - (1280 - 48 - 202 / 2.75 * 2.0)) <= 1
          and f720['icon_label_tap_dy'] == int(round(-60 / 2.75 * 2.0)),
          (f720['anchor_header_y'], f720['anchor_input_bar_y'], f720['icon_label_tap_dy']))

    cal = lp.reference_profile()
    lp.apply_calibration(cal, {'top_delta': 40, 'bottom_delta': -30})
    scan_cal = cal['safe_click_scan_crop']
    close_ys_cal = [cal[k][1] for k in lp._SCAN_COVER_POINTS]
    check('apply_calibration：顶部/居中/底部锚点按偏移平移',
          cal['panel_outside_close_point'] == (540, 520) and cal['normal_win_close_point'] == (540, 1520)
          and cal['fudai_default_button_point'] == (540, 1832)
          and cal['icon_label_strip_crop'] == (25, 315, 565, 470) and cal['normal_button_crop'] == (306, 1797, 780, 1887)
          and cal['anchor_header_y'] == 219 and cal['anchor_input_bar_y'] == 1928
          and cal['calibrated'] is True and cal['anchor_offsets'] == {'top_delta': 40, 'bottom_delta': -30},
          (cal['panel_outside_close_point'], cal['normal_win_close_point'], cal['fudai_default_button_point']))
    check('apply_calibration：安全扫描区同步平移并仍覆盖全部关闭点',
          scan_cal[0] == 0 and scan_cal[2] == 1080 and scan_cal[1] <= min(close_ys_cal) and scan_cal[3] >= max(close_ys_cal)
          and 0 <= scan_cal[1] < scan_cal[3] <= 2160, scan_cal)
    cal_big = lp.reference_profile()
    lp.apply_calibration(cal_big, {'top_delta': 3000, 'bottom_delta': 3000})
    bad_cal = []
    for key in list(lp._POINT_ANCHORS) + list(lp._RECT_ANCHORS):
        val = cal_big.get(key)
        if isinstance(val, tuple) and len(val) == 2 and not (0 <= val[1] < 2160):
            bad_cal.append((key, val))
        if isinstance(val, tuple) and len(val) == 4 and not (0 <= val[1] < val[3] <= 2160):
            bad_cal.append((key, val))
    check('apply_calibration：极端偏移被钳制在屏幕内且裁剪框不反转',
          not bad_cal and 0 <= cal_big['safe_click_scan_crop'][1] < cal_big['safe_click_scan_crop'][3] <= 2160, bad_cal[:3])

    k1 = lp.calibration_key({'width': 1080, 'height': 2400, 'density': 440, 'nav_mode': 2,
                             'model': 'Xiaomi MIX 2S', 'douyin_version': '41.7.0'})
    k2 = lp.calibration_key({'width': 1080, 'height': 2400, 'density': 440, 'nav_mode': 2,
                             'model': 'Xiaomi MIX 2S', 'douyin_version': '41.8.0'})
    k3 = lp.calibration_key({'width': 1080, 'height': 2400, 'density': 480, 'nav_mode': 2,
                             'model': 'Xiaomi MIX 2S', 'douyin_version': '41.7.0'})
    check('calibration_key 含机型/分辨率/密度/导航/抖音版本且随版本/密度变化',
          k1 == 'Xiaomi_MIX_2S|1080x2400|440dpi|nav2|v41.7.0' and k1 != k2 and k1 != k3, (k1, k2))

    prof_metrics = {'width': 1080, 'height': 2400, 'density': 440, 'nav_mode': 2,
                    'model': 'TestPhone', 'douyin_version': '41.7.0'}
    with tempfile.TemporaryDirectory() as prof_dir:
        check('未保存档案时 get_saved_calibration 返回 None', lp.get_saved_calibration(prof_dir, prof_metrics) is None)
        ok_save = lp.save_device_calibration(prof_dir, prof_metrics, 36, -24, extra={'anchors': {'top': {'found': True}}})
        rec = lp.get_saved_calibration(prof_dir, prof_metrics)
        with open(os.path.join(prof_dir, lp.DEVICE_PROFILES_FILE), 'r', encoding='utf-8') as fp:
            raw_prof = json.load(fp)
        check('device_profiles.json 按设备键保存并读回校准偏移',
              ok_save and rec is not None and rec['top_delta'] == 36 and rec['bottom_delta'] == -24
              and rec['model'] == 'TestPhone' and rec['douyin_version'] == '41.7.0'
              and list(raw_prof['profiles'].keys()) == [lp.calibration_key(prof_metrics)], rec)
        prof_metrics2 = dict(prof_metrics, model='OtherPhone')
        lp.save_device_calibration(prof_dir, prof_metrics2, -12, 8)
        check('不同机型档案独立保存、互不覆盖',
              lp.get_saved_calibration(prof_dir, prof_metrics)['top_delta'] == 36
              and lp.get_saved_calibration(prof_dir, prof_metrics2)['top_delta'] == -12
              and len(lp.load_device_profiles(prof_dir)['profiles']) == 2)
        with open(os.path.join(prof_dir, lp.DEVICE_PROFILES_FILE), 'w', encoding='utf-8') as fp:
            fp.write('{broken')
        check('device_profiles.json 损坏时不抛异常且视为空档案',
              lp.get_saved_calibration(prof_dir, prof_metrics) is None
              and lp.load_device_profiles(prof_dir)['profiles'] == {})
        lp.save_device_calibration(prof_dir, prof_metrics, 0, 0)
        check('偏移为 0 的档案不套用（回退基础布局）', lp.get_saved_calibration(prof_dir, prof_metrics) is None)

    with tempfile.TemporaryDirectory() as prof_dir:
        m_cal = {'width': 1080, 'height': 2400, 'density': 440, 'nav_mode': 2, 'model': 'TestPhone',
                 'douyin_version': '41.7.0', 'status_bar_h': 0, 'nav_bar_h': 0}
        lp.save_device_calibration(prof_dir, m_cal, 40, -20)
        app_c = FudaiEngine.__new__(FudaiEngine)
        app_c.base_dir = prof_dir
        prof_c = app_c.apply_screen_metrics(m_cal)
        base_m = resolve_profile(m_cal)
        check('apply_screen_metrics 自动套用已保存的机型校准档案',
              prof_c.get('calibrated') is True and prof_c['anchor_offsets'] == {'top_delta': 40, 'bottom_delta': -20}
              and prof_c['panel_outside_close_point'][1] == base_m['panel_outside_close_point'][1] + 40
              and prof_c['fudai_default_button_point'][1] == base_m['fudai_default_button_point'][1] - 20
              and app_c.layout_info.get('calibrated') is True and '锚点校准' in describe_layout(m_cal, prof_c),
              (prof_c.get('anchor_offsets'), app_c.layout_info))
        app_n = FudaiEngine.__new__(FudaiEngine)
        app_n.base_dir = os.path.join(prof_dir, 'empty')
        prof_n = app_n.apply_screen_metrics(m_cal)
        check('无校准档案时保持公式布局原样',
              prof_n == base_m and app_n.layout_info.get('calibrated') is False)

    def _mk_check_app(tmpdir, metrics):
        a = FudaiEngine.__new__(FudaiEngine)
        a.device_id = 'offline'
        a.base_dir = tmpdir
        a.data_dir = tmpdir
        a.current_room = {'key': 'name:主播A', 'name': '主播A'}
        a.operation = mock.Mock()
        a.operation.capture_screen = mock.Mock(return_value=True)
        a.apply_screen_metrics(metrics)
        return a

    with tempfile.TemporaryDirectory() as prof_dir:
        m_chk = {'width': 1080, 'height': 2400, 'density': 440, 'nav_mode': 2, 'model': 'CheckPhone',
                 'douyin_version': '41.7.0', 'status_bar_h': 0, 'nav_bar_h': 0}
        a_ck = _mk_check_app(prof_dir, m_chk)
        base_ck = lp.resolve_profile(m_chk)
        exp_top = base_ck['anchor_header_y']
        exp_bot = base_ck['anchor_input_bar_y']
        calls_ck = []

        def _fake_anchor_boxes(box, picname, change_color=0):
            calls_ck.append((tuple(box), picname))
            if picname == 'anchor_top':
                return [{'text': '1.8万本场点赞', 'cx': 300, 'cy': exp_top + 50}]
            return [{'text': '说点什么...', 'cx': 160, 'cy': exp_bot + 30}]

        a_ck.find_ocr_text_boxes = mock.Mock(side_effect=_fake_anchor_boxes)
        r_ck = a_ck.run_anchor_self_check(force=True)
        rec_ck = lp.get_saved_calibration(prof_dir, m_chk)
        check('锚点自检：顶部+50/底部+30 偏差→自动校准并写入 device_profiles.json',
              r_ck['status'] == 'calibrated' and r_ck['top_delta'] == 50 and r_ck['bottom_delta'] == 30
              and a_ck.profile['anchor_offsets'] == {'top_delta': 50, 'bottom_delta': 30}
              and a_ck.profile['panel_outside_close_point'][1] == base_ck['panel_outside_close_point'][1] + 50
              and a_ck.profile['fudai_default_button_point'][1] == base_ck['fudai_default_button_point'][1] + 30
              and rec_ck is not None and rec_ck['top_delta'] == 50 and rec_ck['bottom_delta'] == 30
              and calls_ck[0][1] == 'anchor_top' and calls_ck[1][1] == 'anchor_bottom', (r_ck, rec_ck))
        a_ck.find_ocr_text_boxes = mock.Mock(side_effect=_fake_anchor_boxes)
        r_ck2 = a_ck.run_anchor_self_check(force=True)
        check('锚点自检幂等：已校准后再检偏差在容差内→ok 且不叠加偏移',
              r_ck2['status'] == 'ok' and a_ck.profile['anchor_offsets'] == {'top_delta': 50, 'bottom_delta': 30},
              r_ck2)
        a_ck.find_ocr_text_boxes = mock.Mock(side_effect=RuntimeError('should not call'))
        r_cd = a_ck.run_anchor_self_check()
        check('锚点自检冷却：同一房间冷却期内不重复 OCR',
              r_cd['status'] == 'skipped' and r_cd.get('message') == 'cooldown' and not a_ck.find_ocr_text_boxes.called)

    with tempfile.TemporaryDirectory() as prof_dir:
        m_ok = {'width': 1080, 'height': 2400, 'density': 440, 'nav_mode': 2, 'model': 'OkPhone',
                'douyin_version': '41.7.0', 'status_bar_h': 0, 'nav_bar_h': 0}
        a_ok = _mk_check_app(prof_dir, m_ok)
        exp_top_ok = a_ok.profile['anchor_header_y']
        exp_bot_ok = a_ok.profile['anchor_input_bar_y']
        a_ok.find_ocr_text_boxes = mock.Mock(side_effect=lambda box, picname, cc=0: (
            [{'text': '1.8万本场点赞', 'cy': exp_top_ok + 5}] if picname == 'anchor_top'
            else [{'text': '说点什么...', 'cy': exp_bot_ok - 5}]))
        r_ok = a_ok.run_anchor_self_check(force=True)
        check('锚点自检：偏差在容差内→ok 不修改布局、不写档案',
              r_ok['status'] == 'ok' and not a_ok.profile.get('calibrated')
              and lp.get_saved_calibration(prof_dir, m_ok) is None, r_ok)

        a_rej = _mk_check_app(prof_dir, m_ok)
        exp_top_rej = a_rej.profile['anchor_header_y']
        a_rej.find_ocr_text_boxes = mock.Mock(side_effect=lambda box, picname, cc=0: (
            [{'text': '1.8万本场点赞', 'cy': exp_top_rej + 500}] if picname == 'anchor_top' else []))
        r_rej = a_rej.run_anchor_self_check(force=True)
        check('锚点自检：偏差超过屏幕高度 12%→拒绝校准，保持原布局',
              r_rej['status'] == 'rejected' and not a_rej.profile.get('calibrated')
              and lp.get_saved_calibration(prof_dir, m_ok) is None, r_rej)

        a_err = _mk_check_app(prof_dir, m_ok)
        a_err.find_ocr_text_boxes = mock.Mock(side_effect=RuntimeError('ocr down'))
        r_err = a_err.run_anchor_self_check(force=True)
        check('锚点自检：OCR 异常→error 且不影响布局',
              r_err['status'] == 'error' and not a_err.profile.get('calibrated'), r_err)

        a_skip = _mk_check_app(prof_dir, m_ok)
        a_skip.find_ocr_text_boxes = mock.Mock(return_value=[{'text': '主播名', 'cy': 120}])
        r_skip = a_skip.run_anchor_self_check(force=True)
        check('锚点自检：找不到锚点文字→skipped 保持原布局',
              r_skip['status'] == 'skipped' and r_skip['message'] == '未识别到锚点文字'
              and not a_skip.profile.get('calibrated'), r_skip)

    # 6b) 品牌/活动直播间没有“本场点赞/人看过”时，退回榜单行备用锚点（带货总榜/人气榜/小时榜/直播广场）
    with tempfile.TemporaryDirectory() as prof_dir:
        m_alt = {'width': 1080, 'height': 2400, 'density': 440, 'nav_mode': 2, 'model': 'AltPhone',
                 'douyin_version': '41.7.0', 'status_bar_h': 0, 'nav_bar_h': 0}
        a_alt = _mk_check_app(prof_dir, m_alt)
        exp_alt = a_alt.profile['anchor_header_alt_y']
        exp_bot_alt = a_alt.profile['anchor_input_bar_y']
        a_alt.find_ocr_text_boxes = mock.Mock(side_effect=lambda box, picname, cc=0: (
            [{'text': '带货总榜', 'cx': 127, 'cy': exp_alt + 30},
             {'text': '小时榜', 'cx': 311, 'cy': exp_alt + 29},
             {'text': '直播广场', 'cx': 926, 'cy': exp_alt + 30},
             {'text': '待参与', 'cx': 81, 'cy': 382}] if picname == 'anchor_top'
            else [{'text': '说点什么..', 'cx': 158, 'cy': exp_bot_alt}]))
        r_alt = a_alt.run_anchor_self_check(force=True)
        top_info = (r_alt.get('anchors') or {}).get('top') or {}
        check('锚点自检：顶部无“本场点赞”时退回榜单行备用锚点并校准顶部偏移',
              r_alt['status'] == 'calibrated' and top_info.get('kind') == 'alt'
              and top_info.get('expected_y') == exp_alt and top_info.get('delta') == 30
              and r_alt['top_delta'] == 30 and r_alt['bottom_delta'] == 0
              and a_alt.profile['panel_outside_close_point'][1] == base_m['panel_outside_close_point'][1] + 30,
              (r_alt, top_info))

    # 6c) 桌面状态：layout_ui_summary / UiStatePublisher 写入 device_layout
    with tempfile.TemporaryDirectory() as prof_dir:
        m_ui = {'width': 1080, 'height': 2400, 'density': 440, 'nav_mode': 2, 'model': 'UiPhone',
                'douyin_version': '41.7.0', 'status_bar_h': 0, 'nav_bar_h': 0}
        a_ui = _mk_check_app(prof_dir, m_ui)
        sum_before = a_ui.layout_ui_summary()
        check('layout_ui_summary：未自检时给出机型/分辨率/密度/导航/预设公式/未校准/待执行',
              sum_before.get('model') == 'UiPhone' and sum_before.get('resolution') == [1080, 2400]
              and sum_before.get('density') == 440 and sum_before.get('nav_mode') == 2
              and sum_before.get('source') == 'formula' and sum_before.get('calibrated') is False
              and sum_before.get('anchor_status') == '' and sum_before.get('douyin_version') == '41.7.0',
              sum_before)
        exp_ui_top = a_ui.profile['anchor_header_y']
        exp_ui_bot = a_ui.profile['anchor_input_bar_y']
        a_ui.find_ocr_text_boxes = mock.Mock(side_effect=lambda box, picname, cc=0: (
            [{'text': '1.8万本场点赞', 'cy': exp_ui_top + 40}] if picname == 'anchor_top'
            else [{'text': '说点什么...', 'cy': exp_ui_bot}]))
        r_ui = a_ui.run_anchor_self_check(force=True)
        sum_after = a_ui.layout_ui_summary()
        check('layout_ui_summary：自检校准后带出偏移/已校准/锚点自检状态与命中锚点',
              r_ui['status'] == 'calibrated' and sum_after.get('calibrated') is True
              and sum_after.get('top_delta') == 40 and sum_after.get('bottom_delta') == 0
              and sum_after.get('anchor_status') == 'calibrated' and sum_after.get('anchor_checked_ts')
              and sum_after.get('anchor_top_found') is True and sum_after.get('anchor_bottom_found') is True
              and '校准' in (sum_after.get('anchor_message') or ''), sum_after)
        ui_anchors = sum_after.get('anchors') or {}
        check('layout_ui_summary：anchors 带出顶部/底部命中文字、偏差与类型（供展开面板明细）',
              (ui_anchors.get('top') or {}).get('found') is True
              and (ui_anchors.get('top') or {}).get('text') == '1.8万本场点赞'
              and (ui_anchors.get('top') or {}).get('delta') == 40
              and (ui_anchors.get('bottom') or {}).get('text') == '说点什么...'
              and (ui_anchors.get('bottom') or {}).get('kind') == 'primary',
              ui_anchors)
        ui_pub = UiStatePublisher(os.path.join(prof_dir, 'ui-pub'))
        store_ui = DrawStateStore(os.path.join(prof_dir, 'ui-pub'))
        ui_pub.publish(store_ui, running=True, run_status='running', device_layout=sum_after)
        with open(os.path.join(prof_dir, 'ui-pub', 'ui_state.json'), 'r', encoding='utf-8') as fp:
            ui_json = json.load(fp)
        check('UiStatePublisher.publish 把 device_layout 写入 ui_state.json',
              ui_json.get('device_layout', {}).get('model') == 'UiPhone'
              and ui_json['device_layout'].get('calibrated') is True
              and ui_json['device_layout'].get('anchor_status') == 'calibrated', ui_json.get('device_layout'))
        # publish_ui 真实传参（mock ui_publisher，验证 device_layout 来自 layout_ui_summary）
        a_pub = FudaiEngine.__new__(FudaiEngine)
        a_pub.runtime_state = {'daily_join_count': 1, 'fanclub_coin_spent': 0, 'stats': {}}
        a_pub.risk_config = {'daily_join_limit': 15, 'fanclub_daily_coin_limit': 20}
        a_pub.draw_store = mock.Mock(pending=[])
        a_pub.ui_publisher = mock.Mock()
        a_pub.current_room = {'key': 'name:主播A', 'name': '主播A'}
        a_pub._last_ui_status = 'running'
        a_pub._last_ui_error = ''
        a_pub._last_action_text = '巡检中'
        a_pub.operation = mock.Mock(ocr=None)
        a_pub.layout_info = a_ui.layout_info
        a_pub.screen_metrics = a_ui.screen_metrics
        a_pub.profile = a_ui.profile
        a_pub._last_anchor_check = a_ui._last_anchor_check
        a_pub.publish_ui(force=True)
        pub_kwargs = a_pub.ui_publisher.publish.call_args.kwargs if a_pub.ui_publisher.publish.called else {}
        check('publish_ui 把设备/布局摘要（含校准偏移与锚点自检状态）传给桌面状态发布器',
              isinstance(pub_kwargs.get('device_layout'), dict)
              and pub_kwargs['device_layout'].get('model') == 'UiPhone'
              and pub_kwargs['device_layout'].get('calibrated') is True
              and pub_kwargs['device_layout'].get('top_delta') == 40, pub_kwargs.get('device_layout'))

    # 6d) replay.parse_metrics_arg：简写与 JSON 两种写法
    from replay import parse_metrics_arg
    pm1 = parse_metrics_arg('1080x2400@440')
    pm2 = parse_metrics_arg('720x1280@320,nav=2,status=24,navbar=48,model=Test,ver=41.7.0')
    pm3 = parse_metrics_arg({'width': 1080, 'height': 1920, 'density': 420})
    bad_metrics = False
    try:
        parse_metrics_arg('not-a-metrics')
    except ValueError:
        bad_metrics = True
    check('replay.parse_metrics_arg 支持 WxH@density / 键值对 / JSON 且非法输入报错',
          pm1 == {'width': 1080, 'height': 2400, 'density': 440}
          and pm2 == {'width': 720, 'height': 1280, 'density': 320, 'nav_mode': 2, 'status_bar_h': 24, 'nav_bar_h': 48,
                      'model': 'Test', 'douyin_version': '41.7.0'}
          and pm3 == {'width': 1080, 'height': 1920, 'density': 420}
          and parse_metrics_arg('') is None and bad_metrics, (pm1, pm2, pm3))

    table3 = {
        '-s dev3 shell wm size': b'Physical size: 1080x2400\r\n',
        '-s dev3 shell wm density': b'Physical density: 440\r\n',
        '-s dev3 shell getprop ro.product.model': b'Xiaomi MIX 2S\r\n',
        '-s dev3 shell dumpsys package com.ss.android.ugc.aweme': b'    versionCode=410700\n    versionName=41.7.0\n',
    }
    op4 = AdbDevice(data_dir=TEST_DIR)
    op4._adb = _fake_adb_factory(table3).__get__(op4, AdbDevice)
    m4 = op4.screen_metrics('dev3')
    check('screen_metrics 读取机型与抖音版本号（供 device_profiles 档案键使用）',
          m4['model'] == 'Xiaomi MIX 2S' and m4['douyin_version'] == '41.7.0', m4)

    # ---------- 7) 关键按钮 OCR 找框（福袋图标 / 参与按钮 / 关闭确认按钮） ----------
    with tempfile.TemporaryDirectory() as icon_dir:
        os.makedirs(os.path.join(icon_dir, 'pic'), exist_ok=True)
        PILImage.new('L', (540, 155), 20).save(os.path.join(icon_dir, 'pic', 'fudai_icon_strip.png'))
        a_ic = FudaiEngine.__new__(FudaiEngine)
        a_ic.device_id = 'offline'
        a_ic.data_dir = icon_dir
        a_ic.profile = DEVICE_PROFILE
        a_ic.operation = mock.Mock()
        a_ic.operation.crop_region = mock.Mock(return_value=True)

        def _poly(x, y, w=90, h=28):
            return [[x, y], [x + w, y], [x + w, y + h], [x, y + h]]

        a_ic.operation.ocr = mock.Mock()
        a_ic.operation.ocr.ocr = mock.Mock(return_value=[[[_poly(10, 106), ('已参与', 0.99)]]])
        c1 = a_ic._get_fudai_candidates_by_ocr()
        check('福袋图标：标签框中心(80,395)→图标点击点(80,335)，MIX 2S 与原固定 icon_tap_y 一致',
              len(c1) == 1 and c1[0]['tap_x'] == 80 and c1[0]['tap_y'] == 335
              and c1[0]['kind'] == 'participated', c1)
        a_ic.operation.ocr.ocr = mock.Mock(return_value=[[[_poly(10, 126), ('00:59', 0.99)]]])
        c2 = a_ic._get_fudai_candidates_by_ocr()
        check('福袋图标：标签下移时 tap_y 按标签框几何跟随（415-60=355）',
              len(c2) == 1 and c2[0]['tap_y'] == 355 and c2[0]['kind'] == 'countdown'
              and c2[0]['seconds'] == 59, c2)
        check('福袋图标：几何偏移越界时回退 profile icon_tap_y',
              a_ic._bag_icon_tap_y(100, DEVICE_PROFILE, 275, 430) == DEVICE_PROFILE['icon_tap_y'])

    a_loc = FudaiEngine.__new__(FudaiEngine)
    a_loc.device_id = 'offline'
    a_loc.profile = DEVICE_PROFILE
    a_loc.operation = mock.Mock()
    a_loc.find_ocr_text_boxes = mock.Mock(return_value=[
        {'text': '立即购买', 'cx': 540, 'cy': 1200},
        {'text': '恭喜获得优惠券', 'cx': 540, 'cy': 900},
        {'text': '我知道了', 'cx': 540, 'cy': 1234},
        {'text': 'x', 'cx': 900, 'cy': 1600},
    ])
    hit_close = a_loc.locate_close_button((540, 1508), context='unit_close')
    check('关闭按钮 OCR 找框：过滤禁词正文，选离 profile 固定点最近的关闭/确认按钮',
          hit_close is not None and hit_close['x'] == 540 and hit_close['y'] == 1234
          and hit_close['text'] == '我知道了', hit_close)
    a_loc.find_ocr_text_boxes = mock.Mock(return_value=[{'text': '立即领取', 'cx': 540, 'cy': 1508}])
    check('关闭按钮 OCR 找框：只命中禁词/正文时返回 None（由调用方回退 profile 固定点）',
          a_loc.locate_close_button((540, 1508), context='unit_none') is None)
    a_loc.find_ocr_text_boxes = mock.Mock(side_effect=RuntimeError('ocr down'))
    check('关闭按钮 OCR 找框：OCR 异常返回 None 不抛出',
          a_loc.locate_close_button((540, 1508), context='unit_err') is None)
    a_loc.find_ocr_text_boxes = mock.Mock(return_value=[
        {'text': 'box', 'cx': 300, 'cy': 800}, {'text': 'X', 'cx': 540, 'cy': 1510}])
    hit_x = a_loc.locate_close_button((540, 1508), context='unit_x')
    check('关闭按钮 OCR 找框：单字符 x/X 只完全匹配（box 不误命中）',
          hit_x is not None and hit_x['x'] == 540 and hit_x['y'] == 1510, hit_x)

    a_btn = FudaiEngine.__new__(FudaiEngine)
    a_btn.device_id = 'offline'
    a_btn.profile = DEVICE_PROFILE
    a_btn.operation = mock.Mock()
    a_btn.find_ocr_text_boxes = mock.Mock(return_value=[
        {'text': '参与抽奖', 'cx': 540, 'cy': 1852, 'x1': 470, 'y1': 1830, 'x2': 610, 'y2': 1874}])
    info_btn = {'button': None, 'btn_text': '参与抽奖'}
    check('参与按钮：面板解析缺 button 时用底部按钮区 OCR 找框中心',
          a_btn.resolve_panel_button_point(info_btn) == (540, 1852)
          and a_btn.find_ocr_text_boxes.call_args.args[0] == DEVICE_PROFILE['normal_button_crop'])
    a_btn.find_ocr_text_boxes = mock.Mock(return_value=[])
    check('参与按钮：OCR 找不到时回退 profile fudai_default_button_point',
          a_btn.resolve_panel_button_point(info_btn) == DEVICE_PROFILE['fudai_default_button_point'])
    check('参与按钮：面板解析已有 button 时直接使用其 OCR 中心',
          a_btn.resolve_panel_button_point({'button': ('去发表评论', 533, 1861), 'btn_text': '去发表评论'}) == (533, 1861))

    a_ent = FudaiEngine.__new__(FudaiEngine)
    a_ent.device_id = 'offline'
    a_ent.profile = DEVICE_PROFILE
    a_ent.operation = mock.Mock()
    a_ent.check_in_live_room = mock.Mock(return_value=True)
    a_ent.find_ocr_text_boxes = mock.Mock(return_value=[
        {'text': '点击进入直播间', 'cx': 541, 'cy': 1372, 'x1': 420, 'y1': 1340, 'x2': 660, 'y2': 1404}])
    ok_ent = a_ent.try_click_enter_live_button()
    ent_tap = a_ent.operation.tap.call_args
    check('直播预览页“点击进入直播间”：按钮坐标优先 OCR 找框中心 (541,1372)',
          ok_ent is True and ent_tap is not None and ent_tap.args[1] == 541 and ent_tap.args[2] == 1372, ent_tap)
    a_ent.operation.tap.reset_mock()
    a_ent.find_ocr_text_boxes = mock.Mock(return_value=[{'text': '进入直播间', 'cx': None, 'cy': None}])
    ok_ent2 = a_ent.try_click_enter_live_button()
    ent_tap2 = a_ent.operation.tap.call_args
    check('直播预览页按钮文字框坐标异常时回退 profile enter_live_button_point',
          ok_ent2 is True and ent_tap2 is not None and ent_tap2.args[1] == 540 and ent_tap2.args[2] == 1368, ent_tap2)

    a_rp = FudaiEngine.__new__(FudaiEngine)
    a_rp.device_id = 'offline'
    a_rp.profile = DEVICE_PROFILE
    a_rp.operation = mock.Mock()
    a_rp.safe_click_point = mock.Mock(return_value=True)
    a_rp.locate_close_button = mock.Mock(return_value={'x': 533, 'y': 1470, 'text': '×'})
    a_rp.close_panel_outside = mock.Mock()
    a_rp.parse_open_fudai_panel = mock.Mock(return_value={'is_panel': False})
    a_rp.close_any_fudai_dialog({'kind': 'red_packet'})
    rp_call = a_rp.safe_click_point.call_args_list[0] if a_rp.safe_click_point.call_args_list else None
    check('红包卡关闭：OCR 找框命中时点击 OCR 关闭按钮中心并走 safe_click_point',
          rp_call is not None and tuple(rp_call.args[:2]) == (533, 1470), rp_call)

    if fails:
        print('\nRESULT: FAILED (%d)' % len(fails))
        return 1
    print('\nRESULT: ALL PASS')
    return 0


if __name__ == '__main__':
    sys.exit(main())
