# -*- coding: utf-8 -*-
"""屏幕布局解析：把参考机（1080×2160 / 440dpi）上验证过的点位与裁剪框，按“锚点 + dp”换算到任意安卓分辨率。

设计要点：
- 参考模板以 1080×2160 像素记录（与原 DEVICE_PROFILE 逐像素一致），每个键在 _ANCHORS 里声明锚点：
  水平 left / center / right，垂直 top / center / bottom；
- 同分辨率 1080×2160（默认密度）直接返回已验证预设，原机型行为零变化；
- 其他分辨率按 `px = dp × density / 160` 换算：底部元素贴“屏幕底 - 导航栏”，顶部元素贴“状态栏下”，
  居中元素贴屏幕中心，从而兼容 16:9 / 18:9 / 19.5:9 / 20:9 / 21:9 等不同比例；
- 屏幕参数由 device_ops.screen_metrics() 通过 ADB 自动读取；读不到的项用宽度比例兜底。
"""
import copy
import json
import os
import re
import time

REF_WIDTH = 1080
REF_HEIGHT = 2160
REF_DENSITY = 440
REF_SCALE = REF_DENSITY / 160.0  # 2.75 px/dp

DEVICE_PROFILES_FILE = 'device_profiles.json'
PROFILES_VERSION = 1

# 参考机（1080×2160）验证过的像素布局；新增键为原先内联 1080×2400 基准裁剪换算到 2160 后的实际像素
_REFERENCE_PIXELS = {
    'name': 'Xiaomi MIX 2S 1080x2160',
    'douyin_version': '41.7.0',
    'resolution': (1080, 2160),

    # 点击点
    'panel_outside_close_point': (540, 480),
    'close_panel_retry_point': (540, 280),
    'red_packet_close_point': (540, 1475),
    'centered_card_close_point': (540, 1510),
    'tuangou_win_close_point': (540, 1458),
    'super_win_close_point': (532, 1588),
    'normal_win_close_point': (540, 1515),
    'super_no_award_ok_point': (540, 1234),
    'no_award_x_close_point': (540, 1508),
    'overlay_result_x_point': (540, 1520),
    'overlay_result_ok_point': (540, 1311),
    'comment_send_fallback_point': (958, 1035),
    'pip_cancel_fallback_point': (325, 1450),
    'fanclub_panel_fallback_point': (543, 1872),
    'fudai_default_button_point': (540, 1862),
    'enter_live_button_point': (540, 1368),
    'live_tab_fallback_point': (250, 137),
    'live_tab_first_avatar_point': (113, 390),
    'live_tab_first_preview_point': (540, 1000),

    # 手势 / 交互阈值
    'room_switch_swipe': (540, 1400, 540, 700),
    'safe_click_scan_crop': (0, 260, 1080, 1700),
    'fanclub_card_tap_dy': -110,
    'fanclub_card_tap_min_y': 500,

    # 福袋图标 / 面板 / 开奖弹窗 OCR 裁剪框
    'icon_label_strip_crop': (25, 275, 565, 430),
    'icon_tap_y': 335,
    'icon_label_min_cy': 355,
    'icon_label_tap_dy': -60,
    'super_title_crop': (240, 850, 850, 1105),
    'super_countdown_crop': (450, 1070, 1045, 1260),
    'super_content_crop': (200, 1150, 1045, 1420),
    'tuangou_countdown_crop': (350, 1050, 730, 1160),
    'tuangou_content_crop': (360, 1160, 1035, 1290),
    'normal_unjoined_countdown_crop': (50, 1125, 360, 1260),
    'normal_unjoined_content_crop': (60, 1560, 1035, 1705),
    'normal_unjoined_prize_crop': (315, 1125, 1035, 1295),
    'normal_joined_countdown_crop': (360, 1140, 730, 1255),
    'normal_joined_content_crop': (150, 600, 930, 1000),
    'normal_button_crop': (306, 1827, 780, 1917),
    'panel_parse_crop': (40, 540, 1040, 1995),
    'panel_state_crop': (380, 1250, 700, 1360),
    'draw_title_crop': (140, 420, 940, 545),
    'draw_tuangou_title_crop': (140, 850, 940, 980),
    'draw_result_body_crop_super': (140, 420, 940, 720),
    'draw_result_body_crop_normal': (200, 540, 880, 720),
    'result_dialog_ocr_crop': (90, 420, 990, 1700),

    # 直播间判定 / 恢复链 OCR 裁剪框
    'center_popup_crop': (90, 450, 990, 1500),
    'live_header_crop': (30, 80, 1080, 240),
    'live_input_crop': (20, 1880, 460, 2040),
    'live_feed_bar_crop': (20, 1850, 1060, 2030),
    'live_preview_enter_crop': (260, 1290, 820, 1450),
    'top_tabs_crop': (40, 105, 1080, 180),
    'top_tabs_boxes_crop': (40, 95, 1080, 190),
    'live_tab_avatars_crop': (20, 260, 1080, 470),
    'zhibo_status_crop': (350, 90, 740, 270),

    # 粉丝团 / 评论 / 小窗提示 OCR 裁剪框
    'fanclub_drawer_crop': (30, 450, 1050, 2080),
    'fanclub_dialog_crop': (120, 450, 1000, 1900),
    'fudai_fanclub_rows_crop': (50, 1490, 1035, 1805),
    'comment_send_crop': (600, 750, 1070, 2000),
    'pip_prompt_crop': (80, 1340, 1000, 1530),

    # 房间身份 / 头像签名
    'room_identity_crop': (0, 60, 700, 220),
    'room_identity_max_left': 380,
    'avatar_crop': (38, 92, 112, 175),
    'avatar_sig_size': (16, 16),

    # 直播间 OCR 锚点自检参考位置（MIX 2S 实测：顶部“本场点赞/人看过”文字中心 y、
    # 顶部备用锚点“带货总榜/人气榜/小时榜/直播广场”榜单行文字中心 y、底部输入栏提示文字中心 y）
    'anchor_header_y': 179,
    'anchor_header_alt_y': 252,
    'anchor_input_bar_y': 1958,

    # 原先内联 1080×2400 基准坐标的裁剪框（换算到 1080×2160 实际像素后收口到 profile）
    'robot_verification_crop': (143, 795, 936, 1242),
    'captcha_prompt_crop': (130, 711, 680, 783),
    'captcha_face_crop': (340, 1273, 700, 1366),
    'order_confirm_crop': (370, 108, 700, 198),
}

# 点位锚点：(水平, 垂直) ∈ left/center/right × top/center/bottom
_POINT_ANCHORS = {
    'panel_outside_close_point': ('center', 'top'),
    'close_panel_retry_point': ('center', 'top'),
    'red_packet_close_point': ('center', 'center'),
    'centered_card_close_point': ('center', 'center'),
    'tuangou_win_close_point': ('center', 'center'),
    'super_win_close_point': ('center', 'center'),
    'normal_win_close_point': ('center', 'center'),
    'super_no_award_ok_point': ('center', 'center'),
    'no_award_x_close_point': ('center', 'center'),
    'overlay_result_x_point': ('center', 'center'),
    'overlay_result_ok_point': ('center', 'center'),
    'comment_send_fallback_point': ('right', 'center'),
    'pip_cancel_fallback_point': ('center', 'center'),
    'fanclub_panel_fallback_point': ('center', 'bottom'),
    'fudai_default_button_point': ('center', 'bottom'),
    'enter_live_button_point': ('center', 'center'),
    'live_tab_fallback_point': ('left', 'top'),
    'live_tab_first_avatar_point': ('left', 'top'),
    'live_tab_first_preview_point': ('center', 'center'),
}

# 裁剪框锚点：ax 表示矩形水平方向贴哪一侧，ay 表示垂直方向贴哪一侧
_RECT_ANCHORS = {
    'icon_label_strip_crop': ('left', 'top'),
    'super_title_crop': ('center', 'bottom'),
    'super_countdown_crop': ('right', 'bottom'),
    'super_content_crop': ('right', 'bottom'),
    'tuangou_countdown_crop': ('center', 'bottom'),
    'tuangou_content_crop': ('right', 'bottom'),
    'normal_unjoined_countdown_crop': ('left', 'bottom'),
    'normal_unjoined_content_crop': ('right', 'bottom'),
    'normal_unjoined_prize_crop': ('right', 'bottom'),
    'normal_joined_countdown_crop': ('center', 'bottom'),
    'normal_joined_content_crop': ('center', 'bottom'),
    'normal_button_crop': ('center', 'bottom'),
    'panel_parse_crop': ('center', 'bottom'),
    'panel_state_crop': ('center', 'bottom'),
    'draw_title_crop': ('center', 'center'),
    'draw_tuangou_title_crop': ('center', 'center'),
    'draw_result_body_crop_super': ('center', 'center'),
    'draw_result_body_crop_normal': ('center', 'center'),
    'result_dialog_ocr_crop': ('center', 'center'),
    'center_popup_crop': ('center', 'center'),
    'live_header_crop': ('right', 'top'),
    'live_input_crop': ('left', 'bottom'),
    'live_feed_bar_crop': ('center', 'bottom'),
    'live_preview_enter_crop': ('center', 'center'),
    'top_tabs_crop': ('right', 'top'),
    'top_tabs_boxes_crop': ('right', 'top'),
    'live_tab_avatars_crop': ('right', 'top'),
    'zhibo_status_crop': ('center', 'top'),
    'fanclub_drawer_crop': ('center', 'bottom'),
    'fanclub_dialog_crop': ('center', 'center'),
    'fudai_fanclub_rows_crop': ('center', 'bottom'),
    'comment_send_crop': ('right', 'bottom'),
    'pip_prompt_crop': ('center', 'center'),
    'room_identity_crop': ('left', 'top'),
    'avatar_crop': ('left', 'top'),
    'robot_verification_crop': ('center', 'center'),
    'captcha_prompt_crop': ('center', 'center'),
    'captcha_face_crop': ('center', 'center'),
    'order_confirm_crop': ('center', 'top'),
}

# 标量类键：top=顶部锚点绝对 y；bottom=底部锚点绝对 y；relative=相对偏移；left=左锚点绝对 x；const=不缩放
_SCALAR_KINDS = {
    'icon_tap_y': 'top',
    'icon_label_min_cy': 'top',
    'icon_label_tap_dy': 'relative',
    'fanclub_card_tap_min_y': 'bottom',
    'fanclub_card_tap_dy': 'relative',
    'room_identity_max_left': 'left',
    'avatar_sig_size': 'const',
    'anchor_header_y': 'top',
    'anchor_header_alt_y': 'top',
    'anchor_input_bar_y': 'bottom',
}

# 逻辑常量：swipe_room 内部再按分辨率从 1080×2400 基准换算，这里保持逻辑基准不变
_LOGICAL_KEYS = {'room_switch_swipe'}

# 安全点击网关扫描区必须覆盖的关闭/确认类点位（公式解析后按这些点位自动扩边）
_SCAN_COVER_POINTS = (
    'panel_outside_close_point', 'close_panel_retry_point', 'red_packet_close_point',
    'centered_card_close_point', 'tuangou_win_close_point', 'super_win_close_point',
    'normal_win_close_point', 'super_no_award_ok_point', 'no_award_x_close_point',
    'overlay_result_x_point', 'overlay_result_ok_point', 'pip_cancel_fallback_point',
    'fanclub_panel_fallback_point', 'fudai_default_button_point', 'comment_send_fallback_point',
)

_PRESET_SIZES = {(1080, 2160): (380, 460)}  # 分辨率 -> 允许的默认密度范围（覆盖 MIX 2S 的 400~440）


def reference_profile():
    """返回参考机（1080×2160）的完整像素 profile（深拷贝，可直接修改）。"""
    profile = copy.deepcopy(_REFERENCE_PIXELS)
    profile['layout_source'] = 'preset'
    return profile


def _pick_size(metrics):
    width = metrics.get('width')
    height = metrics.get('height')
    if width and height:
        return int(width), int(height)
    size = metrics.get('override_size') or metrics.get('physical_size')
    if isinstance(size, (tuple, list)) and len(size) == 2:
        return int(size[0]), int(size[1])
    return REF_WIDTH, REF_HEIGHT


def _pick_density(metrics):
    for key in ('density', 'override_density', 'physical_density'):
        value = metrics.get(key)
        if value:
            try:
                return int(value)
            except (TypeError, ValueError):
                continue
    return None


def _clamp(value, low, high):
    return max(low, min(high, value))


def _resolve_point(anchor, ref_xy, width, height, top_inset, bottom_inset, scale):
    ax, ay = anchor
    xr, yr = ref_xy
    if ax == 'left':
        x = xr / REF_SCALE * scale
    elif ax == 'right':
        x = width - (REF_WIDTH - xr) / REF_SCALE * scale
    else:
        x = width / 2.0 + (xr - REF_WIDTH / 2.0) / REF_SCALE * scale
    if ay == 'top':
        y = top_inset + yr / REF_SCALE * scale
    elif ay == 'bottom':
        y = height - bottom_inset - (REF_HEIGHT - yr) / REF_SCALE * scale
    else:
        y = height / 2.0 + (yr - REF_HEIGHT / 2.0) / REF_SCALE * scale
    return (_clamp(int(round(x)), 0, max(0, width - 1)),
            _clamp(int(round(y)), 0, max(0, height - 1)))


def _resolve_rect(anchor, ref_rect, width, height, top_inset, bottom_inset, scale):
    ax, ay = anchor
    x1r, y1r, x2r, y2r = ref_rect
    box_w = (x2r - x1r) / REF_SCALE * scale
    box_h = (y2r - y1r) / REF_SCALE * scale
    if ax == 'left':
        x1 = x1r / REF_SCALE * scale
    elif ax == 'right':
        x1 = width - (REF_WIDTH - x2r) / REF_SCALE * scale - box_w
    else:
        cx = width / 2.0 + ((x1r + x2r) / 2.0 - REF_WIDTH / 2.0) / REF_SCALE * scale
        x1 = cx - box_w / 2.0
    if ay == 'top':
        y1 = top_inset + y1r / REF_SCALE * scale
    elif ay == 'bottom':
        y1 = height - bottom_inset - (REF_HEIGHT - y2r) / REF_SCALE * scale - box_h
    else:
        cy = height / 2.0 + ((y1r + y2r) / 2.0 - REF_HEIGHT / 2.0) / REF_SCALE * scale
        y1 = cy - box_h / 2.0
    ix1 = _clamp(int(round(x1)), 0, max(0, width - 2))
    iy1 = _clamp(int(round(y1)), 0, max(0, height - 2))
    ix2 = _clamp(int(round(x1 + box_w)), ix1 + 1, width)
    iy2 = _clamp(int(round(y1 + box_h)), iy1 + 1, height)
    return (ix1, iy1, ix2, iy2)


def resolve_profile(metrics=None):
    """根据屏幕参数解析本机布局 profile。

    metrics 可包含：width/height（有效分辨率）、density（有效密度）、status_bar_h、nav_bar_h、model。
    同分辨率 1080×2160 且密度正常时直接返回已验证预设；否则按锚点 + dp 公式换算。
    """
    m = dict(metrics or {})
    width, height = _pick_size(m)
    density = _pick_density(m)
    preset_range = _PRESET_SIZES.get((width, height))
    if preset_range and (density is None or preset_range[0] <= density <= preset_range[1]):
        profile = reference_profile()
        profile['resolution'] = (width, height)
        if m.get('model'):
            profile['name'] = str(m['model'])
        return profile

    top_inset = max(0, int(m.get('status_bar_h') or 0))
    bottom_inset = max(0, int(m.get('nav_bar_h') or 0))
    top_inset = min(top_inset, int(height * 0.2))
    bottom_inset = min(bottom_inset, int(height * 0.2))
    scale = (float(density) / 160.0) if density else REF_SCALE * (float(width) / REF_WIDTH)

    profile = {}
    for key, value in _REFERENCE_PIXELS.items():
        if key in ('name', 'douyin_version', 'resolution'):
            continue
        if key in _POINT_ANCHORS:
            profile[key] = _resolve_point(_POINT_ANCHORS[key], value, width, height, top_inset, bottom_inset, scale)
        elif key in _RECT_ANCHORS:
            profile[key] = _resolve_rect(_RECT_ANCHORS[key], value, width, height, top_inset, bottom_inset, scale)
        elif key == 'safe_click_scan_crop':
            continue  # 待所有关闭点位解析完后统一计算（见下方）
        elif key in _SCALAR_KINDS:
            kind = _SCALAR_KINDS[key]
            if kind == 'const':
                profile[key] = value
            elif kind == 'top':
                profile[key] = _clamp(int(round(top_inset + value / REF_SCALE * scale)), 0, height - 1)
            elif kind == 'bottom':
                profile[key] = _clamp(int(round(height - bottom_inset - (REF_HEIGHT - value) / REF_SCALE * scale)), 0, height - 1)
            elif kind == 'left':
                profile[key] = _clamp(int(round(value / REF_SCALE * scale)), 0, width - 1)
            else:  # relative
                profile[key] = int(round(value / REF_SCALE * scale))
        elif key in _LOGICAL_KEYS:
            profile[key] = value
        else:
            profile[key] = value
    # 全宽弹窗扫描区：默认上贴状态栏下、下贴导航栏上，并按所有关闭/确认点位自动扩边（短屏 16:9 也覆盖全部关闭点）
    ref_scan = _REFERENCE_PIXELS['safe_click_scan_crop']
    y1 = top_inset + (ref_scan[1] / REF_SCALE) * scale
    y2 = height - bottom_inset - ((REF_HEIGHT - ref_scan[3]) / REF_SCALE) * scale
    close_ys = [profile[k][1] for k in _SCAN_COVER_POINTS if isinstance(profile.get(k), tuple)]
    if close_ys:
        margin = 28 / REF_SCALE * scale
        y1 = min(y1, min(close_ys) - margin)
        y2 = max(y2, max(close_ys) + margin)
    y1 = _clamp(int(round(y1)), top_inset, max(top_inset, height - bottom_inset - 2))
    y2 = _clamp(int(round(y2)), y1 + 1, max(y1 + 1, height - bottom_inset))
    profile['safe_click_scan_crop'] = (0, y1, width, y2)
    profile['name'] = str(m.get('model') or '{}x{}'.format(width, height))
    profile['douyin_version'] = _REFERENCE_PIXELS['douyin_version']
    profile['resolution'] = (width, height)
    profile['layout_source'] = 'formula'
    return profile


def describe_layout(metrics=None, profile=None):
    """生成便于日志/界面展示的布局摘要。"""
    m = dict(metrics or {})
    prof = profile if isinstance(profile, dict) else resolve_profile(m)
    width, height = prof.get('resolution', (REF_WIDTH, REF_HEIGHT))
    density = _pick_density(m)
    source = prof.get('layout_source', 'formula')
    nav_names = {0: '三键', 1: '双键', 2: '手势'}
    parts = [str(prof.get('name') or '{}x{}'.format(width, height)),
             '{}x{}'.format(width, height)]
    if density:
        parts.append('{}dpi'.format(density))
    nav = m.get('nav_mode')
    if nav in nav_names:
        parts.append(nav_names[nav] + '导航')
    parts.append('预设布局' if source == 'preset' else '锚点换算')
    if prof.get('calibrated'):
        offs = prof.get('anchor_offsets') or {}
        parts.append('锚点校准(上%+d/下%+d)' % (int(offs.get('top_delta') or 0), int(offs.get('bottom_delta') or 0)))
    return ' · '.join(parts)


def profile_scale(profile=None, metrics=None):
    """当前 profile 对应的 px/dp 比例：优先密度，缺失时按宽度比例兜底（与 resolve_profile 一致）。"""
    m = dict(metrics or {})
    density = _pick_density(m)
    if density:
        return float(density) / 160.0
    prof = profile if isinstance(profile, dict) else {}
    resolution = prof.get('resolution') if isinstance(prof.get('resolution'), (tuple, list)) else None
    width = int(resolution[0]) if resolution else _pick_size(m)[0]
    return REF_SCALE * (float(width) / REF_WIDTH)


def apply_calibration(profile, calibration):
    """把设备档案里的锚点偏移（top_delta / bottom_delta，单位像素）应用到 profile（原地修改并返回）。

    顶部锚点加 top_delta，底部锚点加 bottom_delta，居中锚点加两者均值（内容窗口中心位移）；
    safe_click_scan_crop 同步平移并按全部关闭/确认点位扩边，保证安全扫描区始终覆盖关闭点。
    """
    if not isinstance(profile, dict) or not isinstance(calibration, dict):
        return profile
    try:
        top_delta = int(calibration.get('top_delta') or 0)
        bottom_delta = int(calibration.get('bottom_delta') or 0)
    except (TypeError, ValueError):
        return profile
    if top_delta == 0 and bottom_delta == 0:
        return profile
    width, height = profile.get('resolution', (REF_WIDTH, REF_HEIGHT))
    width, height = int(width), int(height)
    center_delta = int(round((top_delta + bottom_delta) / 2.0))

    def _delta_for(ay):
        if ay == 'top':
            return top_delta
        if ay == 'bottom':
            return bottom_delta
        return center_delta

    for key, anchor in _POINT_ANCHORS.items():
        value = profile.get(key)
        if isinstance(value, (tuple, list)) and len(value) == 2:
            y = _clamp(int(value[1]) + _delta_for(anchor[1]), 0, max(0, height - 1))
            profile[key] = (_clamp(int(value[0]), 0, max(0, width - 1)), y)
    for key, anchor in _RECT_ANCHORS.items():
        value = profile.get(key)
        if isinstance(value, (tuple, list)) and len(value) == 4:
            dy = _delta_for(anchor[1])
            y1 = _clamp(int(value[1]) + dy, 0, max(0, height - 2))
            y2 = _clamp(int(value[3]) + dy, y1 + 1, height)
            profile[key] = (int(value[0]), y1, int(value[2]), y2)
    for key, kind in _SCALAR_KINDS.items():
        value = profile.get(key)
        if key not in profile or isinstance(value, bool) or not isinstance(value, (int, float)):
            continue
        if kind == 'top':
            profile[key] = _clamp(int(round(value)) + top_delta, 0, max(0, height - 1))
        elif kind == 'bottom':
            profile[key] = _clamp(int(round(value)) + bottom_delta, 0, max(0, height - 1))
    scan = profile.get('safe_click_scan_crop')
    if isinstance(scan, (tuple, list)) and len(scan) == 4:
        y1 = _clamp(int(scan[1]) + top_delta, 0, max(0, height - 2))
        y2 = _clamp(int(scan[3]) + bottom_delta, y1 + 1, height)
        close_ys = [profile[k][1] for k in _SCAN_COVER_POINTS if isinstance(profile.get(k), tuple)]
        if close_ys:
            margin = max(24, int(round(28 * height / float(REF_HEIGHT))))
            y1 = min(y1, min(close_ys) - margin)
            y2 = max(y2, max(close_ys) + margin)
        y1 = _clamp(y1, 0, max(0, height - 2))
        y2 = _clamp(y2, y1 + 1, height)
        profile['safe_click_scan_crop'] = (int(scan[0]), y1, int(scan[2]), y2)
    profile['calibrated'] = True
    profile['anchor_offsets'] = {'top_delta': top_delta, 'bottom_delta': bottom_delta}
    return profile


def calibration_key(metrics=None):
    """设备档案键：机型 + 分辨率 + 密度 + 导航模式 + 抖音版本（任一变化都视为新档案）。"""
    m = dict(metrics or {})
    width, height = _pick_size(m)
    density = _pick_density(m)
    model = re.sub(r'[^0-9A-Za-z_.-]+', '_', str(m.get('model') or 'unknown').strip()).strip('_') or 'unknown'
    nav = m.get('nav_mode')
    nav_s = 'na' if nav is None else str(nav)
    version = re.sub(r'[^0-9A-Za-z_.-]+', '_', str(m.get('douyin_version') or 'unknown').strip()).strip('_') or 'unknown'
    return '{}|{}x{}|{}dpi|nav{}|v{}'.format(model, width, height, str(density) if density else 'na', nav_s, version)


def device_profiles_path(base_dir):
    return os.path.join(str(base_dir), DEVICE_PROFILES_FILE)


def load_device_profiles(base_dir):
    """读取 device_profiles.json；文件缺失/损坏/未给目录时返回空档案（绝不抛异常）。"""
    data = {'version': PROFILES_VERSION, 'profiles': {}}
    if not base_dir:
        return data
    try:
        path = device_profiles_path(base_dir)
        if os.path.exists(path):
            with open(path, 'r', encoding='utf-8') as fp:
                raw = json.load(fp)
            if isinstance(raw, dict) and isinstance(raw.get('profiles'), dict):
                data['profiles'] = raw['profiles']
                data['version'] = raw.get('version', PROFILES_VERSION)
    except Exception:
        pass
    return data


def get_saved_calibration(base_dir, metrics=None):
    """按当前屏幕参数取已保存的机型校准档案；无档案/偏移为 0/字段异常返回 None。"""
    if not base_dir:
        return None
    key = calibration_key(metrics)
    record = load_device_profiles(base_dir)['profiles'].get(key)
    if not isinstance(record, dict):
        return None
    try:
        top_delta = int(record.get('top_delta') or 0)
        bottom_delta = int(record.get('bottom_delta') or 0)
    except (TypeError, ValueError):
        return None
    if top_delta == 0 and bottom_delta == 0:
        return None
    result = dict(record)
    result['top_delta'] = top_delta
    result['bottom_delta'] = bottom_delta
    return result


def save_device_calibration(base_dir, metrics=None, top_delta=0, bottom_delta=0, extra=None):
    """把校准结果按设备键写入 device_profiles.json（原子写，保留其他设备档案）；失败返回 False。"""
    if not base_dir:
        return False
    path = device_profiles_path(base_dir)
    staging = path + '.tmp'
    try:
        os.makedirs(str(base_dir), exist_ok=True)
        data = load_device_profiles(base_dir)
        key = calibration_key(metrics)
        m = dict(metrics or {})
        width, height = _pick_size(m)
        record = {
            'key': key,
            'model': m.get('model') or '',
            'resolution': [int(width), int(height)],
            'density': _pick_density(m),
            'nav_mode': m.get('nav_mode'),
            'douyin_version': m.get('douyin_version') or '',
            'status_bar_h': m.get('status_bar_h'),
            'nav_bar_h': m.get('nav_bar_h'),
            'top_delta': int(top_delta),
            'bottom_delta': int(bottom_delta),
            'source': 'ocr_self_check',
            'updated_at': time.strftime('%Y-%m-%dT%H:%M:%S'),
        }
        if isinstance(extra, dict):
            for k, v in extra.items():
                if v is not None:
                    record[k] = v
        data['profiles'][key] = record
        data['version'] = PROFILES_VERSION
        with open(staging, 'w', encoding='utf-8') as fp:
            json.dump(data, fp, indent=2, ensure_ascii=False)
        os.replace(staging, path)
        return True
    except Exception:
        try:
            if os.path.exists(staging):
                os.remove(staging)
        except Exception:
            pass
        return False
