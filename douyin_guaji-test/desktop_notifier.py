# -*- coding: utf-8 -*-
"""福袋桌面助手（已停用 Tk 版界面，仅保留只读状态判定/格式化工具与 --check）。

实际桌面窗口由 desktop_notifier.ps1（WPF 紧凑小窗）提供；本模块只读取 ui_state.json，
不调用 ADB、不操作手机。保留本文件是为了让离线测试与命令行检查复用同一套状态文案。
"""
import argparse
import json
import os
import sys
import time
from datetime import datetime

from runtime_store import read_json

PARTICIPATION_LABELS = {
    'joined': '已参与', 'suspected': '疑似参与',
    'not_joined': '未参与', 'unknown': '无法确认',
}
RESULT_LABELS = {
    'win': '已中奖（仅记录，未领取）',
    'tuangou_win': '获得中奖/购买资格（未购买）',
    'no_award': '未中奖', 'unknown': '结果未确认',
}
RUN_LABELS = {
    'running': '运行中', 'resting': '分段休息', 'night_stop': '夜间停跑',
    'low_battery': '低电量停跑', 'stopped': '已停止', 'error': '运行异常',
    'starting': '启动中', 'device_lost': '设备连接丢失', 'captcha': '等待人工验证',
}
NAV_LABELS = {0: '三键导航', 1: '双键导航', 2: '手势导航'}
ANCHOR_STATUS_LABELS = {
    'ok': '通过', 'calibrated': '已校准', 'rejected': '拒绝校准',
    'skipped': '未完成', 'error': 'OCR异常',
}


def _signed(value):
    try:
        num = int(value or 0)
    except (TypeError, ValueError):
        num = 0
    return ('+%d' % num) if num > 0 else str(num)


def layout_text(state):
    """桌面小窗的设备/布局两行摘要（与 desktop_notifier.ps1 的 Get-LayoutView 保持一致）。"""
    dl = state.get('device_layout') if isinstance(state, dict) else None
    if not isinstance(dl, dict):
        return '设备/布局：等待主程序上报'
    res = dl.get('resolution')
    try:
        res_text = '%d×%d' % (int(res[0]), int(res[1]))
    except (TypeError, ValueError, IndexError):
        return '设备/布局：等待主程序上报'
    model = str(dl.get('model') or '未知机型')
    dev_parts = [model, res_text]
    try:
        if int(dl.get('density') or 0) > 0:
            dev_parts.append('%ddpi' % int(dl.get('density')))
    except (TypeError, ValueError):
        pass
    nav = NAV_LABELS.get(dl.get('nav_mode'))
    if nav:
        dev_parts.append(nav)
    source = '预设布局' if dl.get('source') == 'preset' else '锚点换算'
    if dl.get('calibrated'):
        cal_text = '已校准(上%s/下%s)' % (_signed(dl.get('top_delta')), _signed(dl.get('bottom_delta')))
    else:
        cal_text = '未校准'
    status_label = ANCHOR_STATUS_LABELS.get(str(dl.get('anchor_status') or ''))
    if status_label:
        check_text = '锚点自检' + status_label
        ts = dl.get('anchor_checked_ts')
        if ts:
            try:
                check_text += ' ' + format_time(ts)
            except (TypeError, ValueError):
                pass
    else:
        check_text = '锚点自检待执行'
    return '设备：' + ' · '.join(dev_parts) + '\n布局：' + source + ' · ' + cal_text + ' · ' + check_text


def layout_detail_text(state):
    """展开面板里的锚点自检明细：顶部/底部命中文字、实际/期望 y、偏差、抖音版本与自检时间。"""
    dl = state.get('device_layout') if isinstance(state, dict) else None
    if not isinstance(dl, dict) or not dl.get('resolution'):
        return '锚点自检：等待主程序上报'
    anchors = dl.get('anchors') if isinstance(dl.get('anchors'), dict) else {}
    parts = []
    for side, label in (('top', '顶部'), ('bottom', '底部')):
        info = anchors.get(side) if isinstance(anchors.get(side), dict) else {}
        if info.get('found'):
            try:
                delta = int(info.get('delta') or 0)
            except (TypeError, ValueError):
                delta = 0
            suffix = '/备用锚点' if info.get('kind') == 'alt' else ''
            parts.append('%s“%s”y=%s/期望%s(Δ%s%s)' % (
                label, info.get('text') or '', info.get('actual_y'), info.get('expected_y'),
                _signed(delta), suffix))
        else:
            parts.append(label + '未命中')
    text = '锚点自检：' + ' · '.join(parts)
    if dl.get('douyin_version'):
        text += ' · 抖音 ' + str(dl.get('douyin_version'))
    if dl.get('anchor_checked_ts'):
        try:
            text += ' · ' + format_time(dl.get('anchor_checked_ts'))
        except (TypeError, ValueError):
            pass
    return text


def format_countdown(draw_ts, now=None):
    now = time.time() if now is None else now
    try:
        remaining = int(float(draw_ts) - now)
    except (TypeError, ValueError):
        return '--:--'
    if remaining <= 0:
        return '开奖确认中'
    return '%02d:%02d' % (remaining // 60, remaining % 60)


def format_time(ts):
    try:
        return datetime.fromtimestamp(float(ts)).strftime('%H:%M:%S')
    except (TypeError, ValueError, OSError, OverflowError):
        return '--:--:--'


def run_view(state, now=None):
    now = time.time() if now is None else now
    if not state:
        return '尚未收到主程序状态', '#64748b'
    if not state.get('running', False):
        return RUN_LABELS.get(state.get('run_status'), '已停止'), '#64748b'
    heartbeat = float(state.get('heartbeat_at') or state.get('updated_at') or 0)
    # 主程序发评论/加粉丝团等连续 OCR 动作期间可能 30~60 秒不刷新心跳，阈值放宽到 90 秒避免误报“无响应”
    if now - heartbeat > 90:
        return '主程序无响应（保留最后记录）', '#dc2626'
    status = state.get('run_status', 'running')
    if status in ('device_lost', 'error'):
        return RUN_LABELS.get(status, status), '#dc2626'
    return RUN_LABELS.get(status, status), '#16a34a' if status == 'running' else '#d97706'


def result_text(record):
    return RESULT_LABELS.get(record.get('result_status'), '结果未确认')


def main():
    parser = argparse.ArgumentParser(description='福袋桌面助手状态检查（界面由 desktop_notifier.ps1 提供）')
    parser.add_argument('--state-dir', default=os.environ.get('DOUYIN_TEST_DATA_DIR', os.path.dirname(os.path.abspath(__file__))))
    parser.add_argument('--check', action='store_true', help='只检查状态文件并打印摘要，不打开窗口')
    args = parser.parse_args()
    if args.check:
        state = read_json(os.path.join(args.state_dir, 'ui_state.json'), {})
        print(json.dumps({
            'status': run_view(state)[0], 'pending': len(state.get('pending', [])),
            'results': len(state.get('recent_results', [])),
            'layout': layout_text(state).replace('\n', ' · '),
            'layout_detail': layout_detail_text(state),
            'state_dir': args.state_dir,
        }, ensure_ascii=False))
        return 0
    print('桌面窗口请使用 启动桌面助手.bat（desktop_notifier.ps1 / WPF）。')
    return 0


if __name__ == '__main__':
    sys.exit(main())
