import os
import sys

from fudai_engine import FudaiEngine


def keep_system_awake():
    """挂机期间阻止电脑空闲休眠/关闭显示器：仅本进程运行期间生效，退出自动恢复，不修改系统电源计划。"""
    if os.name != 'nt':
        return None
    try:
        import ctypes
        ES_CONTINUOUS = 0x80000000
        ES_SYSTEM_REQUIRED = 0x00000001
        ES_DISPLAY_REQUIRED = 0x00000002
        res = ctypes.windll.kernel32.SetThreadExecutionState(ES_CONTINUOUS | ES_SYSTEM_REQUIRED | ES_DISPLAY_REQUIRED)
        return res if res else None
    except Exception:
        return None


def release_system_awake():
    if os.name != 'nt':
        return
    try:
        import ctypes
        ctypes.windll.kernel32.SetThreadExecutionState(0x80000000)
    except Exception:
        pass


def acquire_single_instance_lock(data_dir):
    """进程级单实例锁：防止重复双击 bat 导致两个主程序同时写状态/重复参与。
    返回文件句柄（成功）、False（已有实例）、None（平台不支持，忽略）。"""
    try:
        import msvcrt
    except ImportError:
        return None
    try:
        os.makedirs(data_dir, exist_ok=True)
        lock_path = os.path.join(data_dir, 'runtime.lock')
        fp = open(lock_path, 'a+')
        try:
            fp.seek(0)
            msvcrt.locking(fp.fileno(), msvcrt.LK_NBLCK, 1)
            fp.seek(0)
            fp.truncate()
            fp.write(str(os.getpid()))
            fp.flush()
            return fp
        except OSError:
            fp.close()
            return False
    except Exception:
        return None


def release_single_instance_lock(lock):
    if not lock:
        return
    try:
        import msvcrt
        lock.seek(0)
        msvcrt.locking(lock.fileno(), msvcrt.LK_UNLCK, 1)
    except Exception:
        pass
    try:
        lock.close()
    except Exception:
        pass


class FudaiRunner:
    """程序入口：等待 ADB 设备就绪后进入主循环，退出时统一收尾。"""

    def __init__(self):
        self.engine = FudaiEngine()

    def run(self):
        """主循环入口；无设备时低频等待重试（循环而非递归，避免长期堆积调用栈）。"""
        try:
            while True:
                serial = self.engine.operation.connect_device()
                if serial:
                    self.engine.run_loop(serial, False, 15)
                    return True
                self.engine._last_ui_error = '未检测到 ADB 设备'
                self.engine.publish_ui(run_status='device_lost', force=True)
                self.engine.operation.wait(10)
        finally:
            self.engine.close()


if __name__ == '__main__':
    base_dir = os.path.dirname(os.path.abspath(__file__))
    data_dir = os.path.abspath(os.environ.get('DOUYIN_TEST_DATA_DIR', base_dir))
    lock = acquire_single_instance_lock(data_dir)
    if lock is False:
        print('已有另一个主程序实例在运行（runtime.lock 被占用），本次退出，避免重复参与。')
        sys.exit(2)
    keep_system_awake()
    try:
        runner = FudaiRunner()
        runner.run()
    finally:
        release_system_awake()
        release_single_instance_lock(lock)
