# -*- coding: utf-8 -*-
"""离线截图回放 / 诊断工具（不连 ADB、不操作手机、不写项目目录）。

在 douyin_guaji-test 目录下用包内 .venv 的 python 执行：
  ..\\.venv\\Scripts\\python.exe replay.py inspect <截图.png> [--metrics 1080x2400@440] [--profile-dir <目录>]
      单图诊断：打印 布局解析 / 图标候选 / 福袋面板解析 / 奖池策略 / 开奖结果(normal/super/tuangou) / 是否在直播间 / 房间名 / 锚点自检
      --metrics 可按其他机型屏幕参数解析布局回放；--profile-dir 会把锚点自检校准结果写入该目录的 device_profiles.json（默认不写正式目录）
  ..\\.venv\\Scripts\\python.exe replay.py run --dir <截图目录> [--manifest cases.json] [--metrics 1080x2400@440] [--verbose]
      批量回归：按 manifest 逐张图断言（OK/FAIL）；用例可单独写 metrics 覆盖默认值；没有 manifest 时退化为“报告模式”只打印识别结果
  ..\\.venv\\Scripts\\python.exe replay.py anchors --dir <截图目录> [--metrics "1080x2160@440;1080x2400@440"]
      批量锚点偏差报告：每张图 × 每组屏幕参数打印 顶部/底部锚点文字、实际/期望 y、偏差与结论（只读，不写校准档案）

manifest 格式见同目录 replay_cases.example.json（list 或 {"cases": [...], "metrics": ...} 均可），
支持的 kind：room_identity / in_live_room / icon_candidates / panel_parse / result / anchor_check。
metrics 支持 JSON 对象或简写 WxH[@density][,nav=N][,status=N][,navbar=N][,model=..][,ver=..]。
每次运行使用系统临时目录作为 DOUYIN_TEST_DATA_DIR，结束时自动清理；device_profiles.json 读写默认也隔离在临时目录，不会修改正式状态文件。
"""
import argparse
import json
import os
import re
import shutil
import sys
import tempfile

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
if BASE_DIR not in sys.path:
    sys.path.insert(0, BASE_DIR)

IMAGE_EXTS = ('.png', '.jpg', '.jpeg', '.bmp')


def parse_metrics_arg(text):
    """解析 --metrics / 用例 metrics：支持 JSON 对象或简写 WxH[@density][,nav=N][,status=N][,navbar=N][,model=..][,ver=..]。

    示例：1080x2400@440 / 720x1280@320,nav=2,status=24,navbar=48 / {"width":1080,"height":2400,"density":440}
    """
    if isinstance(text, dict):
        return dict(text)
    raw = str(text or '').strip()
    if not raw:
        return None
    if raw.startswith('{'):
        data = json.loads(raw)
        return data if isinstance(data, dict) else None
    parts = [p.strip() for p in raw.split(',') if p.strip()]
    head = parts[0]
    density = None
    if '@' in head:
        head, dens = head.split('@', 1)
        if dens.strip().isdigit():
            density = int(dens.strip())
    found = re.fullmatch(r'(\d+)\s*[xX×]\s*(\d+)', head.strip())
    if not found:
        raise ValueError('metrics 格式错误：%r（示例：1080x2400@440 或 {"width":1080,"height":2400,"density":440}）' % text)
    metrics = {'width': int(found.group(1)), 'height': int(found.group(2))}
    if density:
        metrics['density'] = density
    keymap = {
        'nav': 'nav_mode', 'nav_mode': 'nav_mode',
        'status': 'status_bar_h', 'status_bar_h': 'status_bar_h',
        'navbar': 'nav_bar_h', 'nav_bar_h': 'nav_bar_h',
        'model': 'model', 'ver': 'douyin_version', 'douyin_version': 'douyin_version',
    }
    for item in parts[1:]:
        if '=' not in item:
            continue
        key, val = item.split('=', 1)
        key = keymap.get(key.strip().lower())
        if not key:
            continue
        val = val.strip()
        if key in ('model', 'douyin_version'):
            metrics[key] = val
        else:
            try:
                metrics[key] = int(val)
            except ValueError:
                pass
    return metrics


class Replayer:
    """用真实 FudaiEngine + 真实 PaddleOCR 子进程跑离线截图；ADB/点击/等待全部置为 no-op。

    metrics 非空时按指定屏幕参数（分辨率/密度/导航/系统栏）解析布局（可用于多机型回放）；
    profile_dir 为空时 device_profiles.json 读写都隔离在本次临时目录，不碰正式项目目录。
    """

    def __init__(self, metrics=None, profile_dir=None):
        self.tmp = tempfile.mkdtemp(prefix='douyin-replay-')
        os.environ['DOUYIN_TEST_DATA_DIR'] = self.tmp
        os.makedirs(os.path.join(self.tmp, 'pic'), exist_ok=True)
        from fudai_engine import FudaiEngine, DEVICE_PROFILE
        self.app = FudaiEngine()
        # 设备校准档案隔离在临时目录（或调用方指定的 --profile-dir），不读写正式项目目录
        self.profile_dir = profile_dir or self.tmp
        self.app.base_dir = self.profile_dir
        self.DEVICE_PROFILE = DEVICE_PROFILE
        self.metrics = None
        self.app.device_id = 'replay'
        op = self.app.operation
        op.capture_screen = lambda *a, **k: True
        op.tap = lambda *a, **k: True
        op.press_back = lambda *a, **k: True
        op.swipe_gesture = lambda *a, **k: True
        op.wait = lambda *a, **k: None
        op.type_text = lambda *a, **k: True
        self.apply_metrics(metrics)

    def apply_metrics(self, metrics=None):
        """切换回放使用的屏幕参数：不给 metrics 时使用 1080×2160 已验证预设（不调用 initialize，不连 ADB）。"""
        if metrics:
            self.metrics = dict(metrics)
            return self.app.apply_screen_metrics(self.metrics)
        self.metrics = None
        prof = self.DEVICE_PROFILE
        self.app.profile = prof
        res = prof.get('resolution', (1080, 2160))
        self.app.resolution_ratio_x = int(res[0])
        self.app.resolution_ratio_y = int(res[1])
        self.app.screen_metrics = {}
        self.app.layout_info = {
            'resolution': (int(res[0]), int(res[1])),
            'density': None,
            'nav_mode': None,
            'source': 'preset',
            'model': prof.get('name'),
            'calibrated': False,
            'anchor_offsets': {'top_delta': 0, 'bottom_delta': 0},
            'douyin_version': prof.get('douyin_version'),
        }
        self.app._last_anchor_check = None
        return prof

    def close(self):
        try:
            self.app.close()
        except Exception:
            pass
        shutil.rmtree(self.tmp, ignore_errors=True)

    def load_shot(self, image_path):
        dst = os.path.join(self.tmp, 'pic', 'screenshot.png')
        shutil.copyfile(image_path, dst)
        self.app.operation._shot_cache.clear()
        self.app.operation._crop_cache.clear()
        self.app.super_fudai = False
        self.app.tuangou_fudai = False

    def analyze_room(self):
        room = self.app.refresh_room_identity()
        return {'name': room.get('name'), 'key': room.get('key'), 'confidence': room.get('confidence')}

    def analyze_live(self):
        return bool(self.app.check_in_live_room())

    def analyze_icons(self):
        return self.app._get_fudai_candidates_by_ocr()

    def analyze_panel(self):
        from panel_policy import parse_countdown_text
        app = self.app
        info = app.parse_open_fudai_panel()
        out = {'info': info, 'ftype': None, 'seconds': None, 'policy': None}
        if info.get('is_panel'):
            ftype = info.get('kind') or 'normal'
            secs = parse_countdown_text(info.get('time_text') or '')
            out['ftype'] = ftype
            out['seconds'] = secs
            try:
                act, code, reason = app.evaluate_prize_policy(info, ftype, secs)
            except Exception as exc:
                act, code, reason = 'error', 'error', repr(exc)
            out['policy'] = [act, code, reason]
        return out

    def analyze_result(self, super_fudai=False, tuangou_fudai=False):
        app = self.app
        app.super_fudai = bool(super_fudai)
        app.tuangou_fudai = bool(tuangou_fudai)
        res = app.read_draw_result()
        title = getattr(app, '_last_result_title_text', '') or ''
        return res, title

    def analyze_anchor_check(self, persist=False):
        """在当前截图 + 当前布局（预设或 --metrics 解析/已存校准档案）上跑一次 OCR 锚点自检。"""
        return self.app.run_anchor_self_check(force=True, persist=persist)


def _result_str(res):
    return 'none' if not res else str(res)


def cmd_inspect(args):
    path = os.path.abspath(args.image)
    if not os.path.isfile(path):
        print('找不到图片：%s' % path)
        return 2
    try:
        metrics = parse_metrics_arg(getattr(args, 'metrics', ''))
    except Exception as exc:
        print('metrics 参数错误：%r' % exc)
        return 2
    profile_dir = getattr(args, 'profile_dir', '') or None
    rp = Replayer(metrics=metrics, profile_dir=profile_dir)
    try:
        rp.load_shot(path)
        print('=== 单图诊断：%s ===' % path)
        try:
            import layout_profile
            print('[布局解析] ' + layout_profile.describe_layout(getattr(rp.app, 'screen_metrics', {}) or {}, rp.app.profile))
        except Exception as exc:
            print('[布局解析] 异常：%r' % exc)
        try:
            icons = rp.analyze_icons()
            print('[福袋图标候选] %d 个：%s' % (
                len(icons), [(c.get('slot'), c.get('text'), c.get('kind'), c.get('seconds')) for c in icons]))
        except Exception as exc:
            print('[福袋图标候选] 异常：%r' % exc)
        try:
            panel = rp.analyze_panel()
            info = panel['info']
            print('[福袋面板] is_panel=%s kind=%s time=%r' % (info.get('is_panel'), info.get('kind'), info.get('time_text')))
            if info.get('is_panel'):
                print('            prize=%r class=%s btn=%r joined=%s prize_count=%s total_diamonds=%s' % (
                    info.get('prize_raw'), info.get('prize_class'), info.get('btn_text'),
                    info.get('joined_count'), info.get('prize_count'), info.get('total_diamonds')))
                if panel.get('policy'):
                    print('            策略(%s, 剩余=%ss) -> %s %s | %s' % (
                        panel['ftype'], panel['seconds'], panel['policy'][0], panel['policy'][1], panel['policy'][2]))
                if info.get('tasks'):
                    print('            tasks=%s' % [(t.get('text'), t.get('done')) for t in info.get('tasks')])
        except Exception as exc:
            print('[福袋面板] 异常：%r' % exc)
        for label, sf, tf in (('normal', False, False), ('super', True, False), ('tuangou', False, True)):
            try:
                res, title = rp.analyze_result(sf, tf)
                if res:
                    print('[开奖结果 %s] %r | 标题/正文=%r' % (label, res, title[:60]))
            except Exception as exc:
                print('[开奖结果 %s] 异常：%r' % (label, exc))
        try:
            print('[直播间判定] %s' % rp.analyze_live())
        except Exception as exc:
            print('[直播间判定] 异常：%r' % exc)
        try:
            print('[房间身份] %s' % rp.analyze_room())
        except Exception as exc:
            print('[房间身份] 异常：%r' % exc)
        try:
            anchor = rp.analyze_anchor_check(persist=bool(profile_dir))
            anchors = anchor.get('anchors') or {}
            print('[锚点自检] status=%s top=%r bottom=%r | %s' % (
                anchor.get('status'), anchors.get('top'), anchors.get('bottom'), anchor.get('message')))
            if profile_dir:
                prof_file = os.path.join(profile_dir, 'device_profiles.json')
                print('           校准档案：%s（%s）' % (
                    prof_file, '已写入/更新' if os.path.isfile(prof_file) else '未生成（本次无需校准）'))
        except Exception as exc:
            print('[锚点自检] 异常：%r' % exc)
        return 0
    finally:
        rp.close()


def _expect_failures(kind, actual, expect):
    fails = []
    expect = expect or {}
    if kind == 'room_identity':
        name = (actual or {}).get('name') or ''
        key = (actual or {}).get('key') or ''
        if 'name_contains' in expect and expect['name_contains'] not in name:
            fails.append('name_contains %r 不在 %r 中' % (expect['name_contains'], name))
        if 'key_contains' in expect and expect['key_contains'] not in key:
            fails.append('key_contains %r 不在 %r 中' % (expect['key_contains'], key))
    elif kind == 'in_live_room':
        if 'expect' in expect and bool(actual) != bool(expect['expect']):
            fails.append('直播间判定 %r != 期望 %r' % (actual, expect['expect']))
    elif kind == 'icon_candidates':
        actual = actual or []
        if 'count' in expect and len(actual) != int(expect['count']):
            fails.append('图标候选数 %d != 期望 %d' % (len(actual), int(expect['count'])))
        if 'first_text_contains' in expect:
            txt = (actual[0].get('text') if actual else '') or ''
            if expect['first_text_contains'] not in txt:
                fails.append('首个候选文本 %r 不含 %r' % (txt, expect['first_text_contains']))
    elif kind == 'panel_parse':
        info = (actual or {}).get('info') or {}
        if 'is_panel' in expect and bool(info.get('is_panel')) != bool(expect['is_panel']):
            fails.append('is_panel %r != 期望 %r' % (info.get('is_panel'), expect['is_panel']))
        want_type = expect.get('type', expect.get('kind'))
        if want_type is not None and (info.get('kind') or '') != want_type:
            fails.append('面板类型 %r != 期望 %r' % (info.get('kind'), want_type))
        if 'time_text' in expect and (info.get('time_text') or '') != expect['time_text']:
            fails.append('倒计时 %r != 期望 %r' % (info.get('time_text'), expect['time_text']))
        if 'prize_class' in expect and (info.get('prize_class') or '') != expect['prize_class']:
            fails.append('奖品类型 %r != 期望 %r' % (info.get('prize_class'), expect['prize_class']))
        if 'prize_contains' in expect and expect['prize_contains'] not in (info.get('prize_raw') or ''):
            fails.append('奖品 %r 不含 %r' % (info.get('prize_raw'), expect['prize_contains']))
        if 'btn_contains' in expect and expect['btn_contains'] not in (info.get('btn_text') or ''):
            fails.append('按钮 %r 不含 %r' % (info.get('btn_text'), expect['btn_contains']))
        if 'policy_action' in expect:
            act = ((actual or {}).get('policy') or [None])[0]
            if act != expect['policy_action']:
                fails.append('奖池策略 %r != 期望 %r' % (act, expect['policy_action']))
    elif kind == 'result':
        res = (actual or (False, ''))[0]
        if _result_str(res) != str(expect.get('result')):
            fails.append('开奖结果 %r != 期望 %r' % (_result_str(res), str(expect.get('result'))))
    elif kind == 'anchor_check':
        res = actual or {}
        if 'status' in expect and res.get('status') != expect['status']:
            fails.append('status %r != 期望 %r' % (res.get('status'), expect['status']))
        for key in ('top_delta', 'bottom_delta'):
            if key in expect:
                try:
                    got = int(res.get(key) or 0)
                except (TypeError, ValueError):
                    got = None
                if got != int(expect[key]):
                    fails.append('%s %r != 期望 %r' % (key, res.get(key), expect[key]))
        anchors = res.get('anchors') or {}
        for side in ('top', 'bottom'):
            side_info = anchors.get(side) or {}
            if (side + '_found') in expect and bool(side_info.get('found')) != bool(expect[side + '_found']):
                fails.append('%s_found %r != 期望 %r' % (side, bool(side_info.get('found')), expect[side + '_found']))
            if (side + '_text_contains') in expect:
                txt = str(side_info.get('text') or '')
                if expect[side + '_text_contains'] not in txt:
                    fails.append('%s_text %r 不含 %r' % (side, txt, expect[side + '_text_contains']))
        if 'calibrated' in expect and (res.get('status') == 'calibrated') != bool(expect['calibrated']):
            fails.append('calibrated %r != 期望 %r' % (res.get('status') == 'calibrated', expect['calibrated']))
    else:
        fails.append('未知 kind：%r' % kind)
    return fails


def _run_case(rp, case, base_dir, default_metrics=None):
    rel = case.get('file')
    if not rel:
        return None, ['case 缺少 file 字段']
    path = rel if os.path.isabs(rel) else os.path.join(base_dir, rel)
    if not os.path.isfile(path):
        return None, ['找不到图片：%s' % path]
    kind = case.get('kind')
    flags = case.get('flags') or {}
    case_metrics = case.get('metrics')
    metrics = parse_metrics_arg(case_metrics) if case_metrics is not None else default_metrics
    rp.apply_metrics(metrics)
    rp.load_shot(path)
    if kind == 'room_identity':
        actual = rp.analyze_room()
    elif kind == 'in_live_room':
        actual = rp.analyze_live()
    elif kind == 'icon_candidates':
        actual = rp.analyze_icons()
    elif kind == 'panel_parse':
        actual = rp.analyze_panel()
    elif kind == 'result':
        actual = rp.analyze_result(flags.get('super_fudai', False), flags.get('tuangou_fudai', False))
    elif kind == 'anchor_check':
        actual = rp.analyze_anchor_check(persist=False)
    else:
        return None, ['未知 kind：%r' % kind]
    return actual, _expect_failures(kind, actual, case.get('expect') or {})


def _describe(kind, actual):
    if kind == 'room_identity':
        return 'name=%r key=%r conf=%r' % ((actual or {}).get('name'), (actual or {}).get('key'), (actual or {}).get('confidence'))
    if kind == 'in_live_room':
        return 'live=%r' % actual
    if kind == 'icon_candidates':
        return 'icons=%s' % [(c.get('slot'), c.get('text'), c.get('kind'), c.get('seconds')) for c in (actual or [])]
    if kind == 'panel_parse':
        info = (actual or {}).get('info') or {}
        return 'is_panel=%r kind=%r time=%r prize=%r class=%r btn=%r policy=%r' % (
            info.get('is_panel'), info.get('kind'), info.get('time_text'), info.get('prize_raw'),
            info.get('prize_class'), info.get('btn_text'), (actual or {}).get('policy'))
    if kind == 'result':
        res, title = actual if isinstance(actual, tuple) else (actual, '')
        return 'result=%r title=%r' % (_result_str(res), (title or '')[:40])
    if kind == 'anchor_check':
        res = actual or {}
        anchors = res.get('anchors') or {}
        return 'status=%r top=%r bottom=%r message=%r' % (
            res.get('status'), anchors.get('top'), anchors.get('bottom'), res.get('message'))
    return repr(actual)


def cmd_run(args):
    base_dir = os.path.abspath(args.dir)
    if not os.path.isdir(base_dir):
        print('找不到截图目录：%s' % base_dir)
        return 2
    try:
        cli_metrics = parse_metrics_arg(getattr(args, 'metrics', ''))
    except Exception as exc:
        print('metrics 参数错误：%r' % exc)
        return 2
    manifest_path = args.manifest or os.path.join(base_dir, 'cases.json')
    rp = Replayer(metrics=cli_metrics)
    try:
        if os.path.isfile(manifest_path):
            try:
                with open(manifest_path, 'r', encoding='utf-8') as f:
                    data = json.load(f)
                cases = data.get('cases', []) if isinstance(data, dict) else data
                manifest_metrics = parse_metrics_arg(data.get('metrics')) if isinstance(data, dict) and data.get('metrics') else None
            except Exception as exc:
                print('manifest 解析失败：%s (%r)' % (manifest_path, exc))
                return 2
            default_metrics = cli_metrics if cli_metrics is not None else manifest_metrics
            total = len(cases)
            failed = 0
            for idx, case in enumerate(cases, 1):
                try:
                    actual, fails = _run_case(rp, case, base_dir, default_metrics)
                except Exception as exc:
                    actual, fails = None, ['回放异常：%r' % exc]
                name = case.get('file', '?')
                if fails:
                    failed += 1
                    print('FAIL [%d/%d] %s (%s) | %s' % (idx, total, name, case.get('kind'), '；'.join(fails)))
                else:
                    print('OK   [%d/%d] %s (%s)' % (idx, total, name, case.get('kind')))
                if args.verbose or fails:
                    print('           识别结果：%s' % _describe(case.get('kind'), actual))
            print('\nRESULT: %s（通过 %d / 失败 %d / 共 %d）' % (
                'ALL PASS' if failed == 0 else '%d FAILED' % failed, total - failed, failed, total))
            return 1 if failed else 0
        # 没有 manifest：报告模式，只打印每张图的识别结果
        files = sorted(f for f in os.listdir(base_dir) if f.lower().endswith(IMAGE_EXTS))
        if not files:
            print('目录下没有图片（or 没有 cases.json）：%s' % base_dir)
            return 0
        print('未找到 %s，进入报告模式（只打印识别结果，不做断言）：共 %d 张图' % (manifest_path, len(files)))
        for i, name in enumerate(files, 1):
            path = os.path.join(base_dir, name)
            try:
                rp.apply_metrics(cli_metrics)
                rp.load_shot(path)
                icons = rp.analyze_icons()
                panel = rp.analyze_panel()
                info = panel['info']
                res, title = rp.analyze_result(False, False)
                live = rp.analyze_live()
                room = rp.analyze_room()
                print('[%d/%d] %s | room=%r live=%s icons=%d | panel=%s/%r/%r | result(normal)=%r' % (
                    i, len(files), name, (room or {}).get('name'), live, len(icons),
                    info.get('is_panel'), info.get('kind'), info.get('time_text'), _result_str(res)))
                if args.verbose:
                    print('        policy=%r title=%r' % (panel.get('policy'), (title or '')[:40]))
                    try:
                        anchor = rp.analyze_anchor_check(persist=False)
                        print('        anchor=%r %r' % (anchor.get('status'), anchor.get('message')))
                    except Exception as exc:
                        print('        anchor 异常：%r' % exc)
            except Exception as exc:
                print('[%d/%d] %s | 回放异常：%r' % (i, len(files), name, exc))
        return 0
    finally:
        rp.close()


def cmd_anchors(args):
    """批量锚点偏差报告：对目录内每张图 × 每组屏幕参数跑只读锚点自检并打印一行结论。"""
    base_dir = os.path.abspath(args.dir)
    if not os.path.isdir(base_dir):
        print('找不到截图目录：%s' % base_dir)
        return 2
    raw_list = [p.strip() for p in str(getattr(args, 'metrics', '') or '').split(';') if p.strip()]
    if not raw_list:
        raw_list = ['1080x2160@440']
    try:
        metrics_list = [(raw, parse_metrics_arg(raw)) for raw in raw_list]
    except Exception as exc:
        print('metrics 参数错误：%r' % exc)
        return 2
    files = sorted(f for f in os.listdir(base_dir) if f.lower().endswith(IMAGE_EXTS))
    if not files:
        print('目录下没有图片：%s' % base_dir)
        return 0
    rp = Replayer()
    counts = {}
    try:
        print('批量锚点偏差报告：%d 张图 × %d 组屏幕参数' % (len(files), len(metrics_list)))
        for name in files:
            path = os.path.join(base_dir, name)
            for raw, metrics in metrics_list:
                try:
                    rp.apply_metrics(metrics)
                    rp.load_shot(path)
                    res = rp.analyze_anchor_check(persist=False)
                except Exception as exc:
                    print('%s | %s | 异常：%r' % (name, raw, exc))
                    counts['error'] = counts.get('error', 0) + 1
                    continue
                status = res.get('status') or '?'
                counts[status] = counts.get(status, 0) + 1
                anchors = res.get('anchors') or {}

                def _side(side):
                    info = anchors.get(side) or {}
                    if not info.get('found'):
                        return '未命中'
                    return '%s y=%s(期望%s Δ%+d%s)' % (
                        info.get('text') or '', info.get('actual_y'), info.get('expected_y'),
                        int(info.get('delta') or 0), '/备用' if info.get('kind') == 'alt' else '')

                print('%s | %s | status=%s | 顶部=%s | 底部=%s | %s' % (
                    name, raw, status, _side('top'), _side('bottom'), res.get('message') or ''))
        print('汇总：' + ' / '.join('%s=%d' % (k, v) for k, v in sorted(counts.items())))
        return 0
    finally:
        rp.close()


def main(argv=None):
    parser = argparse.ArgumentParser(description='离线截图回放/诊断工具（不连 ADB、不操作手机）')
    sub = parser.add_subparsers(dest='cmd')
    p_ins = sub.add_parser('inspect', help='单图诊断：打印各裁剪区 OCR 与判定结果（含锚点自检）')
    p_ins.add_argument('image', help='截图文件路径')
    p_ins.add_argument('--metrics', default='', help='按指定屏幕参数解析布局回放（如 1080x2400@440 或 JSON）')
    p_ins.add_argument('--profile-dir', default='', help='把锚点自检校准结果写入该目录的 device_profiles.json（默认只读临时目录，不写正式目录）')
    p_run = sub.add_parser('run', help='批量回放截图目录')
    p_run.add_argument('--dir', required=True, help='截图目录（默认在其中找 cases.json）')
    p_run.add_argument('--manifest', default='', help='manifest 路径（默认 <dir>/cases.json）')
    p_run.add_argument('--metrics', default='', help='默认屏幕参数（如 1080x2400@440 或 JSON）；用例自身 metrics 优先')
    p_run.add_argument('--verbose', action='store_true', help='打印每条用例的识别结果')
    p_anc = sub.add_parser('anchors', help='批量锚点偏差报告（多张图 × 多组屏幕参数）')
    p_anc.add_argument('--dir', required=True, help='截图目录')
    p_anc.add_argument('--metrics', default='', help='屏幕参数列表，多组用分号分隔（默认 1080x2160@440）')
    args = parser.parse_args(argv)
    if args.cmd == 'inspect':
        return cmd_inspect(args)
    if args.cmd == 'run':
        return cmd_run(args)
    if args.cmd == 'anchors':
        return cmd_anchors(args)
    parser.print_help()
    return 0


if __name__ == '__main__':
    sys.exit(main())
