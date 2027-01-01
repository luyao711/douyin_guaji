# -*- coding: utf-8 -*-
"""本地一键回归入口（零依赖，不连 ADB / 不连真机）。

用法（在 douyin_guaji-test 目录下）：
  ..\\.venv\\Scripts\\python.exe tests\\run_all.py
依次执行：全部 .py 语法编译检查 → tests\\test_layout.py → tests\\test_offline.py → tests\\test_scheduler.py。
任一步失败返回非 0 退出码。真实截图回放（replay.py）不在此列（需要自备截图）。
"""
import os
import py_compile
import subprocess
import sys

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _compile_all():
    targets = []
    for root_dir in (BASE_DIR, os.path.join(BASE_DIR, 'tests')):
        if not os.path.isdir(root_dir):
            continue
        for name in sorted(os.listdir(root_dir)):
            if name.endswith('.py') and name != 'run_all.py':
                targets.append(os.path.join(root_dir, name))
    bad = []
    for path in targets:
        try:
            py_compile.compile(path, doraise=True)
        except py_compile.PyCompileError as exc:
            bad.append((path, str(exc)))
    print('[1/4] 语法编译检查：%d 个文件，%d 个失败' % (len(targets), len(bad)))
    for path, err in bad:
        lines = (err or '').splitlines()
        print('      FAIL %s | %s' % (path, lines[-1] if lines else ''))
    return not bad


def _run_script(rel):
    path = os.path.join(BASE_DIR, rel)
    print('\n[run] %s' % rel)
    proc = subprocess.run([sys.executable, path], cwd=BASE_DIR)
    return proc.returncode == 0


def main():
    ok_compile = _compile_all()
    ok_layout = _run_script(os.path.join('tests', 'test_layout.py'))
    ok_offline = _run_script(os.path.join('tests', 'test_offline.py'))
    ok_scheduler = _run_script(os.path.join('tests', 'test_scheduler.py'))
    ok = ok_compile and ok_layout and ok_offline and ok_scheduler
    print('\n===== 全量回归结果：%s（语法 %s / test_layout %s / test_offline %s / test_scheduler %s）=====' % (
        'ALL PASS' if ok else 'FAILED',
        'OK' if ok_compile else 'FAIL',
        'OK' if ok_layout else 'FAIL',
        'OK' if ok_offline else 'FAIL',
        'OK' if ok_scheduler else 'FAIL'))
    return 0 if ok else 1


if __name__ == '__main__':
    sys.exit(main())
