# -*- coding: utf-8 -*-
"""配置读写层：集中管理 config.json（schema v2），读取时兼容旧版平铺键名。

v2 结构：
  {
    "config_version": 2,
    "participation": {"target_keywords": [...], "skip_keywords": [...], "comment_pool": [...]},
    "calibration": {"serial_offsets": {"<serial>": <int>}},
    "risk_control": {...}
  }
旧版平铺顶层键只在读取时于内存中升级，不改写原文件。
"""
import json
import os

CONFIG_VERSION = 2

# 旧版顶层键 -> (v2 分组, 新键名)
_LEGACY_TOP_KEYS = {
    'contains_want': ('participation', 'target_keywords'),
    'contains_not_want': ('participation', 'skip_keywords'),
    'video_comment': ('participation', 'comment_pool'),
    'device_offsets': ('calibration', 'serial_offsets'),
}


def config_file(base_dir, filename='config.json'):
    if os.path.isabs(filename):
        return filename
    return os.path.join(base_dir, filename)


def load_raw(base_dir, filename='config.json'):
    """读取原始 JSON（不迁移）；文件缺失或损坏返回空字典。"""
    path = config_file(base_dir, filename)
    if not os.path.exists(path):
        return {}
    try:
        with open(path, 'r', encoding='utf-8') as fp:
            data = json.load(fp)
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _lift_legacy_keys(raw):
    """把旧版平铺键合并进 v2 分组结构（仅内存中处理，已有新键时不覆盖）。"""
    data = dict(raw or {})
    for legacy_key, (section, key) in _LEGACY_TOP_KEYS.items():
        if legacy_key not in data:
            continue
        value = data.pop(legacy_key)
        block = data.get(section)
        if not isinstance(block, dict):
            block = {}
            data[section] = block
        if key not in block:
            block[key] = value
    return data


def load_settings(base_dir, filename='config.json'):
    """返回规范化后的配置字典（兼容 v1 旧键）。"""
    data = _lift_legacy_keys(load_raw(base_dir, filename))
    data.setdefault('config_version', CONFIG_VERSION)
    return data


def get_section(base_dir, section, filename='config.json'):
    data = load_settings(base_dir, filename)
    block = data.get(section)
    return block if isinstance(block, dict) else {}


def get_participation_lists(base_dir, filename='config.json'):
    """返回 (target_keywords, skip_keywords, comment_pool) 三个列表。"""
    block = get_section(base_dir, 'participation', filename)

    def as_list(key):
        value = block.get(key)
        return list(value) if isinstance(value, list) else []

    return as_list('target_keywords'), as_list('skip_keywords'), as_list('comment_pool')


def get_device_offsets(base_dir, filename='config.json'):
    offsets = get_section(base_dir, 'calibration', filename).get('serial_offsets')
    return dict(offsets) if isinstance(offsets, dict) else {}


def remember_device_offset(base_dir, device_id, offset, filename='config.json'):
    """记录某台设备首次识别出的偏移值（已存在不覆盖）；返回是否新增并写盘。"""
    if not device_id:
        return False
    path = config_file(base_dir, filename)
    data = _lift_legacy_keys(load_raw(base_dir, filename))
    calib = data.get('calibration')
    if not isinstance(calib, dict):
        calib = {}
        data['calibration'] = calib
    offsets = calib.get('serial_offsets')
    if not isinstance(offsets, dict):
        offsets = {}
    if str(device_id) in offsets:
        return False
    offsets[str(device_id)] = offset
    calib['serial_offsets'] = offsets
    data['config_version'] = CONFIG_VERSION
    staging = path + '.tmp'
    try:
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
