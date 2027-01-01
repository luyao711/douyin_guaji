# -*- coding: utf-8 -*-
"""独立 OCR 工作进程。超时只终止 OCR 子进程，不触碰手机或主流程状态。"""
import multiprocessing as mp
import os
import time


class OcrTimeoutError(TimeoutError):
    pass


def _worker_main(conn, init_kwargs):
    try:
        import logging as _logging
        import paddle
        paddle.set_device('cpu')
        from paddleocr import PaddleOCR
        # PaddleOCR 每次推理都会向 stderr 打 “angle classifier is not initialized” 警告，屏蔽以保持日志可读
        for _name in ('ppocr', 'paddleocr', 'paddle'):
            try:
                _logging.getLogger(_name).setLevel(_logging.ERROR)
            except Exception:
                pass
        engine = PaddleOCR(**init_kwargs)
        # PaddleOCR 初始化时会把日志级别重置为 INFO，必须在构造之后再统一压到 ERROR
        for _name in list(_logging.root.manager.loggerDict):
            if str(_name).lower().startswith(('ppocr', 'paddle')):
                try:
                    _logging.getLogger(_name).setLevel(_logging.ERROR)
                except Exception:
                    pass
        conn.send(('ready', True, ''))
    except Exception as exc:
        try:
            conn.send(('ready', False, repr(exc)))
        except Exception:
            pass
        conn.close()
        return
    while True:
        try:
            command, payload = conn.recv()
        except (EOFError, OSError):
            break
        if command == 'close':
            break
        if command not in ('predict', 'ocr'):
            continue
        started = time.time()
        try:
            if command == 'predict':
                # PaddleOCR 2.9 只有 ocr()；兼容 3.x 的 predict()
                result = engine.predict(payload) if hasattr(engine, 'predict') else engine.ocr(payload)
                returned = (result, time.time() - started)
            else:
                returned = engine.ocr(payload)
            conn.send(('result', True, returned, ''))
        except Exception as exc:
            conn.send(('result', False, None, repr(exc)))
    conn.close()


def resolve_model_dirs(base_dir):
    """定位 PaddleOCR 模型目录：优先包内 models/paddleocr（便携包自带），再回退用户目录 ~/.paddleocr。
    返回可直接 ** 传给 RestartableOCR 的 kwargs（只包含实际存在的目录，缺省则交给 PaddleOCR 自动处理）。"""
    base = os.path.abspath(base_dir or '.')
    rels = {
        'det_model_dir': os.path.join('whl', 'det', 'ch', 'ch_PP-OCRv4_det_infer'),
        'rec_model_dir': os.path.join('whl', 'rec', 'ch', 'ch_PP-OCRv4_rec_infer'),
        'cls_model_dir': os.path.join('whl', 'cls', 'ch_ppocr_mobile_v2.0_cls_infer'),
    }
    roots = [os.path.join(base, 'models', 'paddleocr'), os.path.join(os.path.expanduser('~'), '.paddleocr')]
    out = {}
    for key, rel in rels.items():
        for root in roots:
            cand = os.path.join(root, rel)
            if os.path.isdir(cand):
                out[key] = cand
                break
    return out


class RestartableOCR:
    def __init__(self, *, timeout=25, init_timeout=180, **init_kwargs):
        self.timeout = float(timeout)
        self.init_timeout = float(init_timeout)
        self.init_kwargs = init_kwargs
        self.restarts = 0
        self.last_error = ''
        self._ctx = mp.get_context('spawn')
        self._process = None
        self._conn = None

    def _stop(self):
        proc, conn = self._process, self._conn
        self._process = None
        self._conn = None
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass
        if proc is not None and proc.is_alive():
            try:
                proc.terminate()
                proc.join(3)
            except Exception:
                pass
            if proc.is_alive():
                try:
                    proc.kill()
                    proc.join(2)
                except Exception:
                    pass

    def _start(self):
        self._stop()
        self._conn, child_conn = self._ctx.Pipe(duplex=True)
        self._process = self._ctx.Process(
            target=_worker_main, args=(child_conn, self.init_kwargs),
            name='douyin-ocr-worker', daemon=True,
        )
        try:
            self._process.start()
        finally:
            # 父进程不再持有子端句柄，避免句柄泄漏并保证 EOF 能及时感知
            try:
                child_conn.close()
            except Exception:
                pass
        deadline = time.monotonic() + self.init_timeout
        while time.monotonic() < deadline:
            if self._conn.poll(0.2):
                kind, ok, message = self._conn.recv()
                if kind == 'ready' and ok:
                    return
                self.last_error = message
                self._stop()
                raise RuntimeError('OCR 初始化失败: ' + str(message))
            if not self._process.is_alive():
                self.last_error = 'OCR 工作进程初始化时退出'
                self._stop()
                raise RuntimeError(self.last_error)
        self.last_error = 'OCR 初始化超时'
        self.restarts += 1
        self._stop()
        raise OcrTimeoutError(self.last_error)

    def _request(self, method, image):
        if self._process is None or not self._process.is_alive():
            self._start()
        try:
            self._conn.send((method, image))
            deadline = time.monotonic() + self.timeout
            while time.monotonic() < deadline:
                if self._conn.poll(0.2):
                    kind, ok, payload, message = self._conn.recv()
                    if kind != 'result':
                        raise RuntimeError('OCR 返回了未知消息')
                    if not ok:
                        raise RuntimeError('OCR 识别失败: ' + message)
                    self.last_error = ''
                    return payload
                if not self._process.is_alive():
                    self._stop()
                    raise RuntimeError('OCR 工作进程意外退出')
            self.restarts += 1
            self.last_error = 'OCR 识别超过 %.1f 秒，已终止工作进程；下次调用自动重启' % self.timeout
            self._stop()
            raise OcrTimeoutError(self.last_error)
        except OcrTimeoutError:
            raise
        except (EOFError, BrokenPipeError, OSError) as exc:
            self.restarts += 1
            self.last_error = 'OCR 进程通信失败: ' + repr(exc)
            self._stop()
            raise RuntimeError(self.last_error) from exc

    def predict(self, image):
        return self._request('predict', image)

    def ocr(self, image):
        return self._request('ocr', image)

    def close(self):
        if self._conn is not None and self._process is not None and self._process.is_alive():
            try:
                self._conn.send(('close', None))
                self._process.join(1)
            except Exception:
                pass
        self._stop()

    def __del__(self):
        try:
            self.close()
        except Exception:
            pass
