# -*- coding: utf-8 -*-
"""电脑端持久化与桌面 UI 快照。所有写入均为原子替换。"""
import copy
import difflib
import json
import os
import re
import time
import uuid


def utc_ts():
    return time.time()


def atomic_write_json(path, data):
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    tmp = path + '.tmp-' + str(os.getpid())
    with open(tmp, 'w', encoding='utf-8') as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)


def read_json(path, default):
    try:
        with open(path, 'r', encoding='utf-8') as f:
            value = json.load(f)
        return value if isinstance(value, type(default)) else copy.deepcopy(default)
    except (OSError, ValueError, TypeError):
        return copy.deepcopy(default)


def normalize_prize(text):
    return re.sub(r'[^0-9a-zA-Z\u4e00-\u9fff]+', '', str(text or '')).lower()


def room_key_core(key):
    """把 room_key 归一化成可比较的主体名；session: 会话键不参与模糊匹配。"""
    s = str(key or '')
    if s.startswith('session:'):
        return ''
    if s.startswith('name:'):
        s = s[5:]
    return normalize_prize(s)


def room_key_matches(key_a, key_b):
    """判断两个房间标识是否指向同一间直播间。

    顶部主播名 OCR 长短不一（如“示例食品旗舰店”与“示例”），不能按字符串全等比较，
    否则开奖轮询会误判换房拒结算、同一福袋也会被重复登记。
    """
    if not key_a or not key_b:
        return False
    if key_a == key_b:
        return True
    a, b = room_key_core(key_a), room_key_core(key_b)
    if not a or not b:
        return False
    if a == b:
        return True
    if len(a) >= 2 and len(b) >= 2 and (a in b or b in a):
        return True
    common = 0
    for x, y in zip(a, b):
        if x != y:
            break
        common += 1
    return common >= 4 and common >= min(len(a), len(b)) * 0.6


def room_key_strong_match(key_a, key_b):
    """强名称匹配：只有“几乎肯定同一间房”时才直接判同房（不再走头像二次确认）。

    强匹配 = 归一化后完全相等；或包含关系且短名 >= 长名 * 0.8（只容忍 OCR 丢少量尾字）；
    或公共前缀 >= 4 且 >= 较短名 * 0.6（容忍中间 1 个误字）。
    像「示例甄选」vs「示例甄选美丽生活」（4/8）这类矩阵号包含关系属于“弱匹配”，交给头像签名判定。
    """
    if not key_a or not key_b:
        return False
    if key_a == key_b:
        return True
    a, b = room_key_core(key_a), room_key_core(key_b)
    if not a or not b:
        return False
    if a == b:
        return True
    shorter, longer = (a, b) if len(a) <= len(b) else (b, a)
    if len(shorter) >= 2 and shorter in longer:
        return len(shorter) >= len(longer) * 0.8
    common = 0
    for x, y in zip(a, b):
        if x != y:
            break
        common += 1
    return common >= 4 and common >= min(len(a), len(b)) * 0.6


def prizes_similar(pa, pb):
    """归一化奖品名相似判断：容忍 OCR 1~2 字噪声（如 警/餐），但数字不同（30钻 vs 50钻）绝不合并。"""
    if not pa or not pb:
        return False
    if pa == pb:
        return True
    if min(len(pa), len(pb)) < 4:
        return False
    short, long = (pa, pb) if len(pa) <= len(pb) else (pb, pa)
    if short in long:
        # 包含关系也要数字 token 对齐：短串里的每个数字必须是长串里的完整数字（防 50钻石 ⊂ 总150钻石 误合并）
        return set(re.findall(r'\d+', short)) <= set(re.findall(r'\d+', long))
    if re.findall(r'\d+', pa) != re.findall(r'\d+', pb):
        return False
    return difflib.SequenceMatcher(None, pa, pb).ratio() >= 0.8


def same_fudai_identity(a, b, time_tolerance=12):
    """槽位不是身份。缺少房间或奖品证据时，拒绝跨记录合并。"""
    if not a or not b:
        return False
    if not room_key_matches(a.get('room_key'), b.get('room_key')) or a.get('type') != b.get('type'):
        return False
    pa, pb = normalize_prize(a.get('prize')), normalize_prize(b.get('prize'))
    if not pa or not pb or not prizes_similar(pa, pb):
        return False
    try:
        return abs(float(a.get('draw_ts', 0)) - float(b.get('draw_ts', 0))) <= time_tolerance
    except (TypeError, ValueError):
        return False


def same_fudai_prize_timing(a, b, time_tolerance=20):
    """房间名 OCR 不稳定时的二次兜底匹配：只比 类型 + 奖品名相似 + 开奖时间差，不看房间名。
    调用方必须再核对头像签名一致，避免跨房误合并。"""
    if not a or not b:
        return False
    if a.get('type') != b.get('type'):
        return False
    pa, pb = normalize_prize(a.get('prize')), normalize_prize(b.get('prize'))
    if not pa or not pb or not prizes_similar(pa, pb):
        return False
    try:
        return abs(float(a.get('draw_ts', 0)) - float(b.get('draw_ts', 0))) <= time_tolerance
    except (TypeError, ValueError):
        return False


class DrawStateStore:
    def __init__(self, data_dir):
        self.data_dir = data_dir
        self.path = os.path.join(data_dir, 'draw_state.json')
        raw = read_json(self.path, {})
        self.pending = raw.get('pending', []) if isinstance(raw.get('pending', []), list) else []
        self.history = raw.get('history', []) if isinstance(raw.get('history', []), list) else []
        self.history = self._trim_history()

    def _trim_history(self):
        """中奖记录（win / tuangou_win）永久保留不淘汰；普通记录保留最近 300 条，保持原有时间顺序。"""
        wins = [h for h in self.history if h.get('result_status') in ('win', 'tuangou_win')]
        others = [h for h in self.history if h.get('result_status') not in ('win', 'tuangou_win')][-300:]
        return sorted(wins + others, key=lambda h: float(h.get('result_ts') or h.get('draw_ts') or 0))

    def save(self):
        self.history = self._trim_history()
        atomic_write_json(self.path, {
            'version': 1, 'updated_at': utc_ts(),
            'pending': self.pending, 'history': self.history,
        })

    def add_or_update(self, record):
        now = utc_ts()
        existing = None
        for item in self.pending:
            if item.get('draw_id') == record.get('draw_id') or same_fudai_identity(item, record, time_tolerance=25):
                existing = item
                break
        if existing is None:
            existing = dict(record)
            existing['draw_id'] = existing.get('draw_id') or uuid.uuid4().hex
            existing.setdefault('created_at', now)
            existing.setdefault('first_seen_ts', now)
            existing.setdefault('participation_status', 'suspected')
            existing.setdefault('last_checked', 0)
            existing.setdefault('result_attempts', 0)
            self.pending.append(existing)
        else:
            draw_id = existing.get('draw_id')
            created_at = existing.get('created_at', now)
            old_status = existing.get('participation_status')
            # 空串/None 不覆盖已有有效值（避免 OCR 失败时把奖品、房间名清空）
            existing.update({k: v for k, v in record.items()
                             if v is not None and not (isinstance(v, str) and v == '')})
            existing['draw_id'] = draw_id
            existing['created_at'] = created_at
            if old_status == 'joined':
                existing['participation_status'] = 'joined'
        existing['updated_at'] = now
        self.save()
        return existing

    def update_participation(self, draw_id, status, evidence=''):
        for item in self.pending:
            if item.get('draw_id') == draw_id:
                old = item.get('participation_status')
                # 只允许升级（suspected -> joined），已确认参与不因一次核验失败被降级
                if old == 'joined' and status != 'joined':
                    status = 'joined'
                item['participation_status'] = status
                if evidence:
                    item['participation_evidence'] = evidence
                item['last_verified_at'] = utc_ts()
                self.save()
                return item
        return None

    def complete(self, draw_id, result_status, evidence='', screenshot='', observed_at=None):
        for idx, item in enumerate(self.pending):
            if item.get('draw_id') == draw_id:
                record = self.pending.pop(idx)
                record.update({
                    'result_status': result_status, 'result_evidence': evidence,
                    'screenshot': screenshot, 'result_ts': observed_at or utc_ts(),
                    'updated_at': utc_ts(),
                })
                self.history.append(record)
                self.history = self._trim_history()
                self.save()
                return record
        return None

    def complete_matching(self, record, result_status, evidence='', screenshot='', observed_at=None):
        # 先按 draw_id 精确匹配，只有外部记录完全没有 draw_id 时才退回身份近似匹配
        rid = record.get('draw_id')
        if rid:
            for item in list(self.pending):
                if item.get('draw_id') == rid:
                    return self.complete(rid, result_status, evidence, screenshot, observed_at)
            return None
        for item in list(self.pending):
            if same_fudai_identity(item, record, time_tolerance=25):
                return self.complete(item.get('draw_id'), result_status, evidence, screenshot, observed_at)
        return None

    def recent_results(self, limit=20):
        result = []
        for item in self.history[-limit:][::-1]:
            public_item = {k: v for k, v in item.items() if k != 'avatar_sig'}
            result.append(copy.deepcopy(public_item))
        return result


class UiStatePublisher:
    def __init__(self, data_dir):
        self.path = os.path.join(data_dir, 'ui_state.json')
        self.last_heartbeat = 0.0
        self.last_publish = 0.0

    def publish(self, store, *, running=True, run_status='running', current_room=None,
                daily_joined=0, daily_limit=0, test_mode=True, device_connected=None,
                last_error='', force=True, fanclub_spent=0, fanclub_limit=20,
                last_action='', today_stats=None, device_layout=None):
        now = utc_ts()
        if not force and now - self.last_publish < 5:
            return
        # 桌面端不需要头像灰度数组；从快照里剥离，避免每次发布都写几十 KB 冗余数据
        pending_public = []
        for item in store.pending:
            public_item = {k: v for k, v in item.items() if k != 'avatar_sig'}
            pending_public.append(copy.deepcopy(public_item))
        payload = {
            'version': 1,
            'updated_at': now,
            'heartbeat_at': now,
            'pid': os.getpid(),
            'running': bool(running),
            'run_status': run_status,
            'current_room': current_room or {},
            'daily_joined': daily_joined,
            'daily_limit': daily_limit,
            'fanclub_spent': int(fanclub_spent or 0),
            'fanclub_limit': int(fanclub_limit or 0),
            'last_action': str(last_action or '')[:200],
            'today_stats': dict(today_stats or {}),
            'device_layout': dict(device_layout) if isinstance(device_layout, dict) else {},
            'test_mode': bool(test_mode),
            'device_connected': device_connected,
            'last_error': last_error or '',
            'pending': pending_public,
            'recent_results': store.recent_results(limit=30),
        }
        atomic_write_json(self.path, payload)
        self.last_heartbeat = now
        self.last_publish = now
