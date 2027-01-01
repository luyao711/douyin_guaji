# -*- coding: utf-8 -*-
"""ADB 设备驱动层：设备发现、截图、点击/滑动/输入、应用控制、电量与分辨率、裁剪与 OCR 封装。

设计要点：
- 所有 adb 调用统一走 _adb()（参数列表、不经 shell、带超时、异常不抛出）；
- 截图走 `adb exec-out screencap -p` 直接把 PNG 回传电脑，不在手机端落盘；
- 同一帧截图/裁剪图用内存缓存复用，避免反复读盘解码；
- OCR 引擎由上层注入（RestartableOCR，带超时重启保护），本模块只负责裁剪图与文本行拼接。
"""
import logging
import os
import random
import re
import shutil
import subprocess
import sys
import time
from datetime import datetime

import numpy as np
from PIL import Image

# 兜底：即使不通过 启动测试版.bat 启动，也把项目自带 platform-tools 加入 PATH，保证 adb 可用
_ADB_DIR = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), 'tools', 'platform-tools')
if os.path.exists(os.path.join(_ADB_DIR, 'adb.exe')) and _ADB_DIR not in os.environ.get('PATH', ''):
    os.environ['PATH'] = _ADB_DIR + os.pathsep + os.environ.get('PATH', '')

_OCR_FIX_TABLE = str.maketrans({
    'O': '0', 'o': '0', 'l': '1', 'I': '1', '|': '1',
    '：': ':', 'S': '5',
})


class AdbDevice:
    """ADB 设备与屏幕 OCR 原语。"""

    def __init__(self, data_dir=None):
        self.ocr = None  # 由上层注入带超时保护的 RestartableOCR；旧接口也可懒加载
        self.base_dir = os.path.dirname(os.path.abspath(__file__))
        self.data_dir = os.path.abspath(data_dir or self.base_dir)
        self.test_mode = True
        self.forbidden_click_actions = {'buy', 'pay', 'withdraw', 'claim', 'order', 'purchase'}
        logging.disable(logging.DEBUG)
        logging.disable(logging.WARNING)
        self.click_jitter_px = 0  # 由上层按 risk_control.click_jitter_px 设置
        self._shot_cache = {}    # 截图路径 -> (mtime, size, PIL.Image)：避免同帧反复读盘解码
        self._crop_cache = {}    # 裁剪图路径 -> (mtime, size, PIL.Image)：避免刚存完 PNG 又立刻读回

    # ── 安全策略 / OCR 引擎 ────────────────────────────────────────────────
    def set_safety_policy(self, test_mode=True):
        self.test_mode = bool(test_mode)

    def _ocr_engine(self):
        if self.ocr is None:
            from ocr_worker import RestartableOCR, resolve_model_dirs
            self.ocr = RestartableOCR(show_log=False, **resolve_model_dirs(self.base_dir))
        return self.ocr

    def _check_click_allowed(self, action):
        act = str(action or 'general').lower()
        if self.test_mode and act in self.forbidden_click_actions:
            raise RuntimeError('测试模式硬性禁止动作: ' + act)

    # ── 统一 adb 调用 ──────────────────────────────────────────────────────
    def _adb(self, *args, timeout=10):
        """执行 adb 子命令：list 传参（不经过 shell）、带超时；成功/失败返回 CompletedProcess，异常返回 None。"""
        argv = ['adb'] + [str(a) for a in args]
        try:
            return subprocess.run(argv, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=timeout)
        except Exception as exc:
            print('adb 命令异常：{} ... {!r}'.format(' '.join(argv[1:5]), exc))
            return None

    # ── 设备发现 ───────────────────────────────────────────────────────────
    def connect_device(self):
        """确定要操作的设备序列号：DOUYIN_DEVICE_ID 优先；单设备直接使用；多设备仅在交互终端手选。
        非交互环境（后台/pythonw）或环境变量不匹配时返回 False，避免误操作其它设备。"""
        res = self._adb('devices', timeout=10)
        if res is None:
            print('adb devices 超时/异常，无法选择设备')
            return False
        text = (res.stdout or b'').decode('utf-8', errors='ignore')
        serials = []
        for raw_line in text.splitlines():
            fields = raw_line.strip().split()
            if len(fields) >= 2 and fields[1] == 'device' and fields[0].lower() != 'list':
                if fields[0] not in serials:
                    serials.append(fields[0])
        if not serials:
            print('当前无设备连接电脑,请检查设备连接情况!')
            return False
        if len(serials) == 1:
            print('当前有一台设备连接，编号:%s.' % serials[0])
            return serials[0]
        preferred = (os.environ.get('DOUYIN_DEVICE_ID') or '').strip()
        if preferred and preferred in serials:
            print('按环境变量 DOUYIN_DEVICE_ID 选择设备：%s' % preferred)
            return preferred
        print('当前存在多台设备连接：%s' % ', '.join(serials))
        try:
            tty = bool(sys.stdin and sys.stdin.isatty())
        except Exception:
            tty = False
        if not tty:
            print('非交互环境不自动选择设备（安全策略）：请拔掉多余设备，或设置环境变量 DOUYIN_DEVICE_ID 指定序列号。')
            return False
        print('输入数字选择对应设备:')
        choices = {}
        for idx, serial in enumerate(serials, start=1):
            info = self._adb('-s', serial, 'shell', 'getprop', 'ro.product.device', timeout=8)
            model = (info.stdout or b'').decode('utf-8', errors='ignore').strip() if info is not None else ''
            print('%s:%s---%s' % (idx, serial, model))
            choices[idx] = serial
        while True:
            try:
                picked = input()
            except EOFError:
                print('读取设备选择失败（无输入），放弃本次选择')
                return False
            try:
                key = int(str(picked).strip())
            except (TypeError, ValueError):
                key = None
            if key in choices:
                return choices[key]
            print('输入不正确，请重新输入：')

    # ── 截图 ───────────────────────────────────────────────────────────────
    def capture_screen(self, device_id, path='pic'):
        """抓取当前屏幕 PNG 到本地（exec-out 直传，不写手机存储）；失败重试，第 2 次失败后尝试 adb reconnect。"""
        folder = os.path.join(self.base_dir, 'target_pic') if path != 'pic' else os.path.join(self.data_dir, 'pic')
        os.makedirs(folder, exist_ok=True)
        target = os.path.join(folder, 'screenshot.png')
        last_error = ''
        for attempt in range(3):
            try:
                proc = subprocess.run(
                    ['adb', '-s', str(device_id), 'exec-out', 'screencap', '-p'],
                    stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=20,
                )
                blob = proc.stdout or b''
                if proc.returncode == 0 and blob.startswith(b'\x89PNG'):
                    staging = target + '.tmp'
                    with open(staging, 'wb') as fh:
                        fh.write(blob)
                    os.replace(staging, target)
                    print('{} 获取屏幕截图'.format(datetime.now().strftime('%H:%M:%S')))
                    return True
                last_error = (proc.stderr or b'').decode('utf-8', errors='ignore')[:160]
                print('截图失败（第{}次）：returncode={}, bytes={}, err={}'.format(attempt + 1, proc.returncode, len(blob), last_error))
            except Exception as exc:
                last_error = str(exc)
                print('截图异常（第{}次）：{}'.format(attempt + 1, exc))
            if attempt < 2:
                self.wait(2)
                if attempt == 1:
                    self.adb_reconnect(device_id)
        raise RuntimeError('adb 截图连续失败: ' + last_error)

    def adb_reconnect(self, device_id=None):
        """尝试让 adb 重新连接设备"""
        try:
            subprocess.run(['adb', 'reconnect'], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=10)
            time.sleep(1)
            result = subprocess.run(['adb', 'devices'], stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=10)
            print("adb reconnect 后设备状态：{}".format(result.stdout.strip().replace('\n', ' | ')))
            return True
        except Exception as e:
            print(f"adb reconnect 异常：{e}")
            return False

    # ── 时间 / 按键 ────────────────────────────────────────────────────────
    def current_hour(self):
        """当前本地时间的小时（0-23）。"""
        return datetime.now().hour

    def press_enter(self, device_id):
        """发送回车键（keyevent 66）；返回 adb 是否执行成功。"""
        res = self._adb('-s', device_id, 'shell', 'input', 'keyevent', 66, timeout=8)
        ok = bool(res is not None and res.returncode == 0)
        print('点击确认键' if ok else '点击确认键失败（adb 超时或返回非0）')
        return ok

    def press_back(self, device_id):
        """发送返回键（keyevent 4）；返回 adb 是否执行成功。"""
        res = self._adb('-s', device_id, 'shell', 'input', 'keyevent', 4, timeout=8)
        ok = bool(res is not None and res.returncode == 0)
        print('点击返回键' if ok else '点击返回键失败（adb 超时或返回非0）')
        return ok

    # ── 电量 / 分辨率 / 屏幕与前台状态 ────────────────────────────────────
    def battery_percent(self, device_id):
        """读取电量百分比；adb 失败或解析不到时返回 -1。"""
        try:
            proc = subprocess.run(
                ['adb', '-s', str(device_id), 'shell', 'dumpsys', 'battery'],
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=10,
            )
            found = re.search(r'level:\s*(\d+)', proc.stdout or '')
            if not found:
                return -1
            return int(found.group(1))
        except Exception as exc:
            print('读取电量异常：{}'.format(exc))
            return -1

    def screen_size(self, device_id):
        """读取有效分辨率 (width, height)：有 Override size（系统显示大小调整）时优先，读取失败抛 ValueError。"""
        res = self._adb('-s', device_id, 'shell', 'wm', 'size', timeout=8)
        payload = (res.stdout or b'').decode('utf-8', errors='ignore') if res is not None else ''
        found = (re.search(r'Override size:\s*(\d+)x(\d+)', payload)
                 or re.search(r'Physical size:\s*(\d+)x(\d+)', payload))
        if not found:
            raise ValueError('Could not find resolution in adb output')
        width, height = int(found.group(1)), int(found.group(2))
        print('设备分辨率为：{}*{}'.format(width, height))
        return width, height

    @staticmethod
    def _parse_window_insets(text, width, height):
        """从 dumpsys window displays 文本解析状态栏/导航栏高度；解析不到返回 (None, None)。"""
        status_h = None
        nav_h = None
        if not text:
            return status_h, nav_h
        # Android 11+：InsetsSource: type=statusBars ... frame=[0,0][1080,72]
        for match in re.finditer(r'type=(\w+)[^\n]*?frame=\[(\d+),(\d+)\]\[(\d+),(\d+)\]', text):
            kind, x1, y1, x2, y2 = match.group(1), int(match.group(2)), int(match.group(3)), int(match.group(4)), int(match.group(5))
            if kind == 'statusBars' and status_h is None:
                status_h = max(0, y2 - y1)
            elif kind == 'navigationBars' and nav_h is None and height and y1 >= height * 0.5:
                nav_h = max(0, y2 - y1)
        # 旧版本：mStableInsets=Insets{left=0, top=0, right=0, bottom=126}
        stable = re.search(r'mStableInsets=Insets\{([^}]*)\}', text)
        if stable:
            fields = dict(re.findall(r'(\w+)=(-?\d+)', stable.group(1)))
            if status_h is None and 'top' in fields:
                status_h = max(0, int(fields['top']))
            if nav_h is None and 'bottom' in fields:
                nav_h = max(0, int(fields['bottom']))
        return status_h, nav_h

    def screen_metrics(self, device_id):
        """一次读取屏幕参数：有效分辨率/密度（Override 优先）、导航模式、状态栏/导航栏高度、机型与抖音版本。
        任何一项读取失败都只置 None，不抛异常；调用方用 layout_profile 兜底。"""
        metrics = {
            'width': None, 'height': None,
            'physical_size': None, 'override_size': None,
            'density': None, 'physical_density': None, 'override_density': None,
            'nav_mode': None, 'status_bar_h': None, 'nav_bar_h': None,
            'model': None, 'douyin_version': None,
        }
        # 1) 分辨率
        try:
            res = self._adb('-s', device_id, 'shell', 'wm', 'size', timeout=8)
            text = (res.stdout or b'').decode('utf-8', errors='ignore') if res is not None else ''
            phys = re.search(r'Physical size:\s*(\d+)x(\d+)', text)
            over = re.search(r'Override size:\s*(\d+)x(\d+)', text)
            if phys:
                metrics['physical_size'] = (int(phys.group(1)), int(phys.group(2)))
            if over:
                metrics['override_size'] = (int(over.group(1)), int(over.group(2)))
            size = metrics['override_size'] or metrics['physical_size']
            if size:
                metrics['width'], metrics['height'] = size
        except Exception:
            pass
        # 2) 密度（Override 优先）
        try:
            res = self._adb('-s', device_id, 'shell', 'wm', 'density', timeout=8)
            text = (res.stdout or b'').decode('utf-8', errors='ignore') if res is not None else ''
            phys = re.search(r'Physical density:\s*(\d+)', text)
            over = re.search(r'Override density:\s*(\d+)', text)
            if phys:
                metrics['physical_density'] = int(phys.group(1))
            if over:
                metrics['override_density'] = int(over.group(1))
            metrics['density'] = metrics['override_density'] or metrics['physical_density']
        except Exception:
            pass
        if metrics['density'] is None:
            try:
                res = self._adb('-s', device_id, 'shell', 'getprop', 'ro.sf.lcd_density', timeout=8)
                val = (res.stdout or b'').decode('utf-8', errors='ignore').strip() if res is not None else ''
                if val.isdigit():
                    metrics['density'] = int(val)
            except Exception:
                pass
        # 3) 导航模式：0=三键 1=双键 2=手势
        try:
            res = self._adb('-s', device_id, 'shell', 'settings', 'get', 'secure', 'navigation_mode', timeout=8)
            val = (res.stdout or b'').decode('utf-8', errors='ignore').strip() if res is not None else ''
            if val.isdigit():
                metrics['nav_mode'] = int(val)
        except Exception:
            pass
        # 4) 状态栏/导航栏高度
        try:
            res = self._adb('-s', device_id, 'shell', 'dumpsys', 'window', 'displays', timeout=10)
            text = (res.stdout or b'').decode('utf-8', errors='ignore') if res is not None else ''
            status_h, nav_h = self._parse_window_insets(text, metrics.get('width'), metrics.get('height'))
            metrics['status_bar_h'] = status_h
            metrics['nav_bar_h'] = nav_h
        except Exception:
            pass
        # 5) 机型（用于 device_profiles.json 设备档案键）
        try:
            res = self._adb('-s', device_id, 'shell', 'getprop', 'ro.product.model', timeout=8)
            val = (res.stdout or b'').decode('utf-8', errors='ignore').strip() if res is not None else ''
            if val:
                metrics['model'] = val
        except Exception:
            pass
        # 6) 抖音版本号（版本改版后旧校准档案自动失效）
        try:
            res = self._adb('-s', device_id, 'shell', 'dumpsys', 'package', 'com.ss.android.ugc.aweme', timeout=10)
            text = (res.stdout or b'').decode('utf-8', errors='ignore') if res is not None else ''
            found = re.search(r'versionName=([^\s]+)', text)
            if found:
                metrics['douyin_version'] = found.group(1)
        except Exception:
            pass
        return metrics

    def archive_screen_snapshot(self, device_id):
        """把当前屏幕另存为 pic/时间戳.png（只在本机复制，不写手机）。"""
        folder = os.path.join(self.data_dir, 'pic')
        os.makedirs(folder, exist_ok=True)
        stamp = datetime.now().strftime('%Y-%m-%d-%H-%M-%S')
        try:
            self.capture_screen(device_id)
        except Exception as exc:
            print('保存截图时截图失败：{}'.format(exc))
        origin = os.path.join(folder, 'screenshot.png')
        if not os.path.exists(origin):
            print('保存截图失败：未找到本地 screenshot.png')
            return
        shutil.copyfile(origin, os.path.join(folder, stamp + '.png'))
        print('已保存截图{}.png'.format(stamp))

    def is_screen_awake(self, device_id):
        """判断手机是否亮屏；adb 异常时返回 None（未知），不冒充已亮屏"""
        try:
            r = subprocess.run(['adb', '-s', str(device_id), 'shell', 'dumpsys', 'power'],
                               stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=10)
            out = r.stdout or ''
            if not out.strip():
                return None
            return ('mWakefulness=Awake' in out) or ('mWakefulness=Awake' in out.replace(' ', ''))
        except Exception as e:
            print(f"检查亮屏状态异常：{e}")
            return None

    def wake_screen(self, device_id):
        """尝试唤醒并解除无密码锁屏"""
        try:
            subprocess.run(['adb', '-s', str(device_id), 'shell', 'input', 'keyevent', 'WAKEUP'],
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=10)
            time.sleep(1)
            subprocess.run(['adb', '-s', str(device_id), 'shell', 'wm', 'dismiss-keyguard'],
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=10)
            time.sleep(1)
            print("已发送唤醒/解除锁屏指令")
        except Exception as e:
            print(f"唤醒手机异常：{e}")

    def keep_screen_on(self, device_id):
        """充电时保持屏幕常亮（stayon true 同时覆盖 USB 与无线充电；不修改系统常亮设置）"""
        try:
            subprocess.run(['adb', '-s', str(device_id), 'shell', 'svc', 'power', 'stayon', 'true'],
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=10)
            print("已设置充电时保持屏幕常亮")
        except Exception as e:
            print(f"设置保持常亮异常：{e}")

    def is_douyin_foreground(self, device_id):
        """判断抖音是否在前台：dumpsys window 的 mCurrentFocus / dumpsys activity 的 mResumedActivity。
        adb 异常时返回 None（未知），不再冒充在前台。"""
        try:
            r = subprocess.run(['adb', '-s', str(device_id), 'shell', 'dumpsys', 'window'],
                               stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=15)
            out = r.stdout or ''
            if not out.strip():
                return None
            for line in out.splitlines():
                if ('mCurrentFocus' in line or 'mFocusedApp' in line) and 'aweme' in line:
                    return True
            r2 = subprocess.run(['adb', '-s', str(device_id), 'shell', 'dumpsys', 'activity', 'activities'],
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=15)
            out2 = r2.stdout or ''
            for line in out2.splitlines():
                if 'mResumedActivity' in line and 'aweme' in line:
                    return True
            return False
        except Exception as e:
            print(f"检查前台包名异常：{e}")
            return None

    def get_battery_info(self, device_id):
        """返回 (电量, 是否在充电)"""
        try:
            r = subprocess.run(['adb', '-s', str(device_id), 'shell', 'dumpsys', 'battery'],
                               stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=10)
            out = r.stdout or ''
            m = re.search(r'level:\s*(\d+)', out)
            level = int(m.group(1)) if m else -1
            charging = ('AC powered: true' in out) or ('USB powered: true' in out) or ('Wireless powered: true' in out)
            return level, charging
        except Exception as e:
            print(f"读取电池信息异常：{e}")
            return -1, False

    # ── 裁剪 / OCR ─────────────────────────────────────────────────────────
    def _open_pil_cached(self, cache, path):
        st = os.stat(path)
        hit = cache.get(path)
        if hit and hit[0] == st.st_mtime and hit[1] == st.st_size:
            return hit[2].copy()
        im = Image.open(path).copy()
        cache[path] = (st.st_mtime, st.st_size, im)
        # 控制缓存规模，避免裁剪名增多时无限膨胀
        if len(cache) > 64:
            for k in list(cache.keys())[:32]:
                cache.pop(k, None)
        return im.copy()

    def crop_region(self, left_up=(0, 63), right_down=(1080, 1620), target='', name=''):
        """从本地截图裁剪一块区域另存为 PNG（同帧内存缓存复用，仍写盘以兼容外部读取）。"""
        base = os.path.join(self.data_dir, 'pic')
        if target:
            base = os.path.join(base, str(target))
        source = os.path.join(base, 'screenshot.png')
        out_path = os.path.join(base, (name or 'cut') + '.png')
        frame = self._open_pil_cached(self._shot_cache, source)
        try:
            region = frame.crop((left_up[0], left_up[1], right_down[0], right_down[1]))
        finally:
            frame.close()
        region.save(out_path)
        stat = os.stat(out_path)
        self._crop_cache[out_path] = (stat.st_mtime, stat.st_size, region.copy())
        return True

    def ocr_region(self, picname='', change_color=0):
        """识别 pic 目录下裁剪图的文字；change_color=1/2 对应两种二值化阈值，其余按灰度原图。"""
        pic_path = os.path.join(self.data_dir, 'pic', (picname or 'cut') + '.png')
        frame = self._open_pil_cached(self._crop_cache, pic_path)
        try:
            gray = frame.convert('L')
            if change_color == 1:
                gray = gray.point(lambda v: 0 if v < 128 else 255)
            elif change_color == 2:
                gray = gray.point(lambda v: 0 if v < 180 else 255)
            pixels = np.array(gray)
        finally:
            frame.close()
        result = self._ocr_engine().ocr(pixels)
        if result == [None]:
            return ''
        return self.join_ocr_lines(result)

    def join_ocr_lines(self, content=None):
        """把 PaddleOCR 结果整理为一段纯文本；空结果或异常返回空串。"""
        try:
            if not content or content[0] is None:
                return ''
            pieces = []
            for line in content[0]:
                if not line or len(line) < 2 or not line[1]:
                    continue
                text = line[1][0]
                if text:
                    pieces.append(text)
            return ''.join(pieces)
        except Exception:
            return ''

    def ocr_region_multi(self, picname='', modes=(0, 1, 2, 3)):
        """关键裁剪 OCR 多策略：0=raw灰度, 1=二值化128, 2=二值化180, 3=自动对比度反色。
        返回 (text, attempts)，attempts 记录每个策略的识别结果，便于失败现场排查。"""
        pic = os.path.join(self.data_dir, 'pic', (picname or 'cut') + '.png')
        attempts = []
        try:
            base = Image.open(pic).convert('L')
        except Exception as e:
            return '', [('open', str(e))]
        for mode in modes:
            try:
                if mode == 0:
                    img = base
                elif mode == 1:
                    img = base.point(lambda x: 0 if x < 128 else 255)
                elif mode == 2:
                    img = base.point(lambda x: 0 if x < 180 else 255)
                elif mode == 3:
                    try:
                        from PIL import ImageOps
                        img = ImageOps.autocontrast(base)
                        img = ImageOps.invert(img)
                    except Exception:
                        img = base
                else:
                    img = base
                result = self._ocr_engine().ocr(np.array(img))
                text = self.join_ocr_lines(result) if result != [None] else ''
                attempts.append((mode, text))
                if text.strip():
                    return text, attempts
            except Exception as e:
                attempts.append((mode, f'ERR:{e}'))
        return '', attempts

    # ── 等待 / 倒计时解析 ──────────────────────────────────────────────────
    def wait(self, seconds=1):
        """等待指定秒数（可为小数），供上层在操作间插入停顿。"""
        duration = float(seconds)
        if duration > 0:
            time.sleep(duration)

    def human_pause(self, min_seconds=1, max_seconds=100):
        """在给定区间内随机停顿数秒，模拟人工操作节奏。"""
        low, high = sorted((int(min_seconds), int(max_seconds)))
        pause_sec = random.randint(low, high)
        print('模拟停顿 {} 秒'.format(pause_sec))
        self.wait(pause_sec)

    def parse_countdown(self, last_time='', observed_ts=None, max_seconds=3600):
        """把 OCR 读到的 mm:ss 倒计时换算成 (剩余秒数, 预计开奖时间戳)。
        observed_ts 传截图完成时刻，避免 OCR 耗时把开奖时间往后推；超过 max_seconds 或格式异常返回 False。"""
        try:
            cleaned = re.sub(r'\s+', '', str(last_time or '')).translate(_OCR_FIX_TABLE)
            minutes = seconds = None
            clock = re.search(r'(\d{2}):(\d{2})', cleaned)
            if clock:
                minutes, seconds = int(clock.group(1)), int(clock.group(2))
            else:
                digits = ''.join(ch for ch in cleaned if ch.isdigit())
                if len(digits) == 4:
                    minutes, seconds = int(digits[:2]), int(digits[2:])
                elif len(digits) > 4:
                    minutes, seconds = int(digits[-4:-2]), int(digits[-2:])
            if minutes is None or seconds is None or seconds >= 60 or minutes >= 60:
                print('时间格式异常:', last_time)
                return False
            remain = minutes * 60 + seconds
            if remain > int(max_seconds):
                print('倒计时超过上限，按异常读数处理:', last_time, '>', max_seconds)
                return False
            print('剩余总秒数：', remain)
            anchor = float(observed_ts) if observed_ts is not None else time.time()
            draw_ts = anchor + remain
            print('预计开奖时间：', datetime.fromtimestamp(draw_ts).strftime('%Y-%m-%d %H:%M:%S'))
            return remain, draw_ts
        except Exception as exc:
            print('解析倒计时异常:', exc)
            return False

    # ── 手势 / 文本输入 ────────────────────────────────────────────────────
    def swipe_gesture(self, device_id, left_up_x=0, left_up_y=0, right_down_x=1080, right_down_y=1500, steps=200):
        """执行一次滑动手势；返回 adb 是否执行成功。"""
        res = self._adb('-s', device_id, 'shell', 'input', 'swipe',
                        left_up_x, left_up_y, right_down_x, right_down_y, steps, timeout=10)
        return res is not None and res.returncode == 0

    def tap(self, device_id, x=500, y=500, action='general'):
        """统一点击出口：测试模式硬阻断禁购/禁提现/禁领奖动作，可选随机抖动；返回 adb 是否执行成功。"""
        self._check_click_allowed(action)
        jitter = int(getattr(self, 'click_jitter_px', 0) or 0)
        px, py = int(x), int(y)
        if jitter > 0:
            px += random.randint(-jitter, jitter)
            py += random.randint(-jitter, jitter)
        px = max(0, px)
        py = max(0, py)
        res = self._adb('-s', device_id, 'shell', 'input', 'tap', px, py, timeout=10)
        ok = res is not None and res.returncode == 0
        if not ok:
            print(f'adb 点击未成功（超时或返回非0）：device={device_id} 落点({px},{py}) action={action}')
        return ok

    def type_text(self, device_id, text):
        """向输入框键入 ASCII 安全文本（空格转 %s，危险字符剔除）；返回 adb 是否执行成功。"""
        cleaned = re.sub(r"[^0-9A-Za-z _.\-]", '', str(text or ''))[:120].strip()
        if not cleaned:
            return False
        res = self._adb('-s', device_id, 'shell', 'input', 'text', cleaned.replace(' ', '%s'), timeout=10)
        return res is not None and res.returncode == 0

    # ── 应用控制 ───────────────────────────────────────────────────────────
    def resolve_package(self, device_id):
        """查找抖音包名（包含 aweme 的 package 行）；失败返回 None。"""
        try:
            res = self._adb('-s', device_id, 'shell', 'pm', 'list', 'packages', timeout=10)
            payload = (res.stdout or b'').decode('utf-8', errors='ignore') if res is not None else ''
            for raw in payload.splitlines():
                row = raw.strip()
                if row.startswith('package:') and 'aweme' in row:
                    return row.split(':', 1)[1].strip()
        except Exception as exc:
            print('获取包名时出错: {}'.format(exc))
        return None

    def launch_app(self, device_id):
        """通过 monkey LAUNCHER intent 启动抖音（不依赖 dumpsys 解析 Activity）。"""
        try:
            pkg = self.resolve_package(device_id) or 'com.ss.android.ugc.aweme'
            self._adb('-s', device_id, 'shell', 'monkey', '-p', pkg,
                      '-c', 'android.intent.category.LAUNCHER', '1', timeout=15)
            print('[{}] 已在设备 {} 启动: {}'.format(datetime.now().strftime('%Y-%m-%d  %H:%M:%S'), device_id, pkg))
            self.wait(3)
        except Exception as exc:
            print('[{}] 启动应用时出错: {}'.format(datetime.now().strftime('%Y-%m-%d  %H:%M:%S'), exc))

    def force_stop_app(self, device_id):
        """强制停止抖音应用。"""
        try:
            pkg = self.resolve_package(device_id) or 'com.ss.android.ugc.aweme'
            res = self._adb('-s', device_id, 'shell', 'am', 'force-stop', pkg, timeout=10)
            ok = res is not None and res.returncode == 0
            suffix = '' if ok else '（adb 失败/超时）'
            print('[{}] 已在设备 {} 关闭: {}{}'.format(datetime.now().strftime('%Y-%m-%d  %H:%M:%S'), device_id, pkg, suffix))
            self.wait(2)
        except Exception as exc:
            print('[{}] 关闭应用时出错: {}'.format(datetime.now().strftime('%Y-%m-%d  %H:%M:%S'), exc))
