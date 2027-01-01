# -*- coding: utf-8 -*-
"""纯规则模块：福袋面板解析、奖池准入策略、粉丝团弹窗判定。

设计原则：本文件不做截图、不发 ADB、不读写文件，只根据 OCR 文本/文本框列表和显式传入的
配置字典返回纯 Python 结果，方便毫秒级离线单元测试。主类通过薄委托方法保持原接口兼容。
"""
import re

def _risk_val(risk_cfg, key, default=None):
    val = (risk_cfg or {}).get(key, default)
    return default if val is None else val


def parse_countdown_text(text):
    """从 OCR 文本解析剩余秒数，兼容 707:47 / 708:09 等误识别"""
    raw_text = str(text) if text else ''
    if not raw_text or any((tok in raw_text for tok in ('昨天', '今天', '·', '年', '月', '日', '回复', '评论', '@'))):
        return None
    if re.match('^\\s*\\d{1,2}[-./]\\d{1,2}', raw_text):
        return None
    norm = re.sub('\\s+', '', raw_text).translate(str.maketrans({'O': '0', 'o': '0', 'l': '1', 'I': '1', '|': '1', '：': ':', 'S': '5'}))
    m = re.search('(\\d{2}):(\\d{2})', norm)
    if m:
        minutes, seconds = (int(m.group(1)), int(m.group(2)))
        if seconds < 60 and minutes < 60:
            return minutes * 60 + seconds
    if not re.fullmatch('[0-9:]+', norm):
        return None
    digits = ''.join((c for c in norm if c.isdigit()))
    if len(digits) == 4:
        minutes, seconds = (int(digits[:2]), int(digits[2:]))
        if seconds < 60 and minutes < 60:
            return minutes * 60 + seconds
    elif len(digits) > 4:
        minutes, seconds = (int(digits[-4:-2]), int(digits[-2:]))
        if seconds < 60 and minutes < 60:
            return minutes * 60 + seconds
    return None

def display_prize(raw_text, ftype):
    """去掉 OCR 混入的倒计时/人数/参考价值，供展示和身份匹配使用。"""
    text = str(raw_text or '').strip()
    if '后开奖' in text:
        text = text.split('后开奖', 1)[1]
    text = re.sub('^(?:品|福袋奖品|福袋商品|（免费购）|\\(免费购\\)|免费购)+', '', text).strip()
    text = re.sub('^(?:去使用|立即使用|去参与|立即参与|去领取|立即领取)+', '', text).strip()
    text = re.sub('(?:共\\s*\\d+\\s*份|份\\s*[¥￥].*)$', '', text).strip()
    text = re.sub('[¥￥]\\s*\\d+(?:\\.\\d+)?\\s*参考价值.*$', '', text).strip()
    text = re.sub('^(总\\d+钻石)(\\d+个福袋)$', '\\1（\\2）', text)
    return (text or str(raw_text or '').strip())[:160]

def extract_btn_watch_seconds(btn_text):
    t = str(btn_text or '').replace(' ', '')
    if '看播' not in t and '观看' not in t:
        return 0
    m = re.search('(\\d{1,2})[:：](\\d{1,2})', t)
    if m:
        return int(m.group(1)) * 60 + int(m.group(2))
    m2 = re.search('(\\d{1,2})分钟', t)
    if m2:
        return int(m2.group(1)) * 60
    return 0

def strip_comment_from_cond(content_text, expected_comment):
    """去掉任务条件文本里的预填评论文案，避免评论内容里的“钻石/下单”等词误触发跳过条件。"""
    text = content_text or ''
    if expected_comment and expected_comment in text:
        text = text.replace(expected_comment, '')
    return text

def match_skip_condition(text, risk_cfg=None):
    risk_cfg = risk_cfg or {}
    text = text or ''
    for cond in risk_cfg.get('skip_conditions', []) or []:
        if not cond or cond not in text:
            continue
        if cond == '钻石' and ('粉丝团' in text or '粉丝灯牌' in text or '灯牌' in text):
            continue
        return cond
    return None

def check_task_rows_skip(info, risk_cfg=None):
    risk_cfg = risk_cfg or {}
    '逐条任务行判断跳过条件；评论文案先从该行剔除。无 tasks 明细时退回 content_text 但先做钻石误伤保护。'
    expected_cm = (info or {}).get('expected_comment') or ''
    rows = (info or {}).get('tasks') or []
    if not rows:
        text = strip_comment_from_cond((info or {}).get('content_text', ''), expected_cm)
        return match_skip_condition(text, risk_cfg=risk_cfg)
    for r in rows:
        t = r.get('text', '')
        t = strip_comment_from_cond(t, expected_cm)
        if '评论' in t and ('：' in t or ':' in t):
            t = re.split('[：:]', t, maxsplit=1)[0] + '评论任务'
        cond = match_skip_condition(t, risk_cfg=risk_cfg)
        if cond:
            return cond
    return None

def required_min_remaining(ftype, content_text='', risk_cfg=None):
    risk_cfg = risk_cfg or {}
    content_text = content_text or ''
    min_map = _risk_val(risk_cfg, 'min_remaining_sec', {'normal': 30, 'tuangou': 15, 'super': 30})
    min_rem = float(min_map.get(ftype, 0) or 0)
    if ftype == 'super':
        m_watch = re.search('(?:看播|观看直播|观看)\\D{0,4}(\\d+)\\s*分钟', content_text or '')
        if m_watch:
            min_rem = max(min_rem, int(m_watch.group(1)) * 60 + 20)
    return min_rem

def evaluate_prize_policy(info, ftype, lastsecond, risk_cfg=None, target_keywords=None, skip_keywords=None):
    risk_cfg = risk_cfg or {}
    target_keywords = target_keywords or []
    "奖池与任务价值准入判定（在类型开关之后、任何参与动作之前执行）。\n\n        优先级（高 -> 低）：\n          P0 安全与类型硬开关：红包弹层/未开启类型由外层拦截；参与任务行命中充值/绑卡/会员/非1钻花钻等跳过词 → 跳过。\n          P1 奖品黑白名单：skip_keywords 命中奖品文本 → 跳过；target_keywords 非空时未命中 → 跳过。\n          P2 看播可行性（实物/钻石统一适用）：看播要求 > max_watch_task_minutes（默认10分钟）→ 跳过；\n             剩余时间 < 看播剩余秒数 + watch_time_buffer_sec（默认45秒）→ 跳过（普通福袋同样适用）。\n          P3 奖品价值门槛：\n             - physical（纯实物）：放行（纯实物优先，不卡人数/份数竞争比）；\n             - diamond（钻石币包）：总钻石池 < min_diamond_pool_total（默认11，即“总10钻石只抽1人”及更小）→ 跳过；\n               只要总钻 ≥11（如总100/10份、总500/50份的多人拼盘）一律放行，份数 OCR 误读也不会误杀总100/500拼盘；\n               份数与总钻都没读到时才退回单份参考（单份≤10 且份数≤2 视为寒酸小包拒掉）；\n             - unknown（奖品没读清）：allow_unknown_prize=False 时跳过，True 时放行但走未知时长上限。\n          P4 倒计时时长上限（决定锁房时长，0=不限）：physical/tuangou ≤ physical_max_remaining_sec（默认 900s，config 同值）、\n             diamond ≤ diamond_max_remaining_sec（默认 240s）、unknown ≤ unknown_max_remaining_sec（默认 300s）；\n             超限返回 ('wait', 'skip_max_remaining')，调用方只忽略到进入上限窗口再重评（不整场放弃）。\n          注：以上门槛均“显式写 0 即生效”（0=关闭/不限），仅配置缺失或为 null 时才回退默认值。\n\n        返回 (action, code, reason)，action ∈ {'ok', 'skip', 'wait'}。\n        "
    info = info or {}
    prize_text = str(info.get('prize_raw') or '')
    cond_hit = check_task_rows_skip(info, risk_cfg=risk_cfg)
    if cond_hit:
        return ('skip', 'skipped_condition', f'任务行命中跳过词“{cond_hit}”')
    for bad in skip_keywords or []:
        if bad and bad in prize_text:
            return ('skip', 'skipped_content', f'奖品命中不想要关键词“{bad}”（{prize_text}）')
    wants = [w for w in target_keywords or [] if w]
    if wants and (not any((w in prize_text for w in wants))):
        return ('skip', 'skipped_content', f'奖品不在想要白名单内（{prize_text}）')
    watch_rem = int(info.get('watch_remaining_sec') or 0)
    watch_min = int(info.get('watch_minutes') or 0)
    need_watch = max(watch_rem, watch_min * 60 if info.get('watch_unmet') else 0)
    max_watch_min = float(_risk_val(risk_cfg, 'max_watch_task_minutes', 10))
    if watch_min > max_watch_min or watch_rem > max_watch_min * 60:
        return ('skip', 'skipped_condition', f'看播任务要求 {watch_min} 分钟（{watch_rem}s）超过上限 {max_watch_min:.0f} 分钟')
    buffer_sec = float(_risk_val(risk_cfg, 'watch_time_buffer_sec', 45))
    if need_watch > 0 and lastsecond is not None and (float(lastsecond) < need_watch + buffer_sec):
        return ('skip', 'skipped_time', f'剩余 {int(lastsecond)}s 不足以完成看播 {int(need_watch)}s + 缓冲 {int(buffer_sec)}s')
    prize_class = info.get('prize_class') or 'unknown'
    min_pool = float(_risk_val(risk_cfg, 'min_diamond_pool_total', 11))
    if prize_class == 'diamond':
        per_unit = info.get('per_unit_diamond')
        total_d = info.get('total_diamonds')
        cnt = info.get('prize_count')
        if total_d is not None:
            if float(total_d) < min_pool:
                return ('skip', 'skipped_content', f'总奖池仅 {total_d} 钻石（份数={cnt}），属“总10钻只抽1人”寒酸包，跳过')
        elif per_unit is not None and 0 < float(per_unit) <= 10 and (cnt is None or int(cnt) <= 2):
            return ('skip', 'skipped_content', f'总钻未读出，仅识别到单份 {per_unit:.0f} 钻且份数 {cnt or 1} 份的小包，跳过')
    elif prize_class == 'unknown':
        if not risk_cfg.get('allow_unknown_prize', True):
            return ('skip', 'skipped_content', '奖品文本未识别且 allow_unknown_prize=False')
        print('奖品文本未明确识别（unknown），按兜底规则放行')
    max_map = {'physical': float(_risk_val(risk_cfg, 'physical_max_remaining_sec', 900)), 'diamond': float(_risk_val(risk_cfg, 'diamond_max_remaining_sec', 240)), 'unknown': float(_risk_val(risk_cfg, 'unknown_max_remaining_sec', 300)), 'tuangou': float(_risk_val(risk_cfg, 'physical_max_remaining_sec', 900))}
    cap = max_map.get(prize_class, 300)
    if cap > 0 and lastsecond is not None and (float(lastsecond) > cap):
        return ('wait', 'skip_max_remaining', f'{prize_class} 奖品剩余 {int(lastsecond)}s 超过参与上限 {int(cap)}s')
    return ('ok', 'ok', f"{prize_class} 奖池通过（份数={info.get('prize_count')} 人数={info.get('joined_count')}）")

def parse_panel_items(items):
    """纯规则解析面板 OCR 文本框（绝对设备坐标），同时支持底部弹层、居中已参与卡和红包卡。"""
    items = items or []
    full = ''.join((str(b.get('text', '')) for b in items))
    head_text = ''.join((str(b.get('text', '')) for b in items if float(b.get('cy', 0) or 0) < 1200))
    empty = {'kind': 'none', 'is_panel': False, 'is_centered': False, 'full_text': full, 'time_text': '', 'content_text': '', 'prize_raw': '', 'button': None, 'btn_text': '', 'fanclub_unmet': False, 'expected_comment': '', 'tasks_text': '', 'joined_count': None, 'prize_count': None, 'total_diamonds': None, 'per_unit_diamond': None, 'prize_class': 'unknown', 'watch_minutes': 0, 'watch_remaining_sec': 0, 'watch_unmet': False, 'tasks': []}
    red_packet_hit = any((k in head_text for k in ('的红包', '团粉红包', '需灯牌', '送灯牌', '抢红包', '去集宝石', '翻转红包')))
    if not red_packet_hit and '福袋' not in full and ('红包' in full) and any((k in full for k in ('开奖', '价值', '抢'))):
        red_packet_hit = True
    if red_packet_hit:
        empty['kind'] = 'red_packet'
        return empty
    btn_candidates = []
    for b in items:
        t = str(b.get('text', ''))
        cy, cx = (b.get('cy', 0), b.get('cx', 0))
        if cy < 1250 or not 260 <= cx <= 820 or '未达成' in t or ('已达成' in t):
            continue
        if len(t.strip()) > 28 or any((k in t for k in ('成为第', '来到直播间', '点赞了', '关注了主播'))):
            continue
        hit = False
        for kw in ('参与成功', '等待开奖', '已参与', '去发表评论', '一键发表评论', '发表评论', '参与抽奖', '立即参与', '开始观看', '开始看播', '继续观看', '还需看播', '无法参与', '剩余时间不足'):
            if kw in t:
                hit = True
                break
        if not hit and '粉丝团' in t and ('加入' in t or '送出' in t or '已加入' in t):
            hit = True
        if hit:
            btn_candidates.append(b)
    button = None
    btn_text = ''
    if btn_candidates:
        btn_candidates.sort(key=lambda b: b['cy'], reverse=True)
        b0 = btn_candidates[0]
        button = (b0['text'], int(b0['cx']), int(b0['cy']))
        btn_text = b0['text']
    kind = 'none'
    if '超级福袋' in full:
        kind = 'super'
    elif '团购福袋' in full:
        kind = 'tuangou'
    elif '倒计时' in full and '福袋' in full or ('参与条件' in full and '福袋' in full) or (btn_text and any((k in btn_text for k in ('发表评论', '参与抽奖', '已参与', '粉丝团')))):
        kind = 'normal'
    if kind == 'none':
        empty['button'] = button
        empty['btn_text'] = btn_text
        return empty
    time_text = ''
    for b in items:
        t = str(b.get('text', '')).replace(' ', '')
        if not 880 < b.get('cy', 0) < 1360 or '后开奖' not in t:
            continue
        m_after = re.search('(\\d{1,2})[:：](\\d{1,2})后开奖', t)
        if m_after:
            time_text = '%02d:%02d' % (int(m_after.group(1)), int(m_after.group(2)))
            break
    for b in items:
        if time_text:
            break
        t = str(b.get('text', ''))
        if '点赞' in t or '参与' in t:
            continue
        if 880 < b.get('cy', 0) < 1360 and parse_countdown_text(t) is not None:
            time_text = t
            break
    if not time_text:
        for b in items:
            if '倒计时' in str(b.get('text', '')) and 880 < b.get('cy', 0) < 1360:
                m = re.search('(\\d{1,2}[:：]\\d{2})', b['text'])
                if m:
                    time_text = m.group(1)
                    break
    header = next((b for b in items if '参与条件' in str(b.get('text', ''))), None)
    if header is None and kind == 'super':
        header = next((b for b in items if '参与任务' in str(b.get('text', ''))), None)
    btn_cy = button[2] if button else 1960
    row_top = header['cy'] if header else 1350
    row_items = [b for b in items if row_top < b.get('cy', 0) < btn_cy - 8 and b.get('cx', 9999) < 870 and ('倒计时' not in b.get('text', '')) and (b.get('cy', 0) > row_top + 12)]
    row_items.sort(key=lambda b: (round(b['cy'] / 30), b['cx']))
    content_text = ' '.join((str(b['text']) for b in row_items))
    tasks_text = content_text
    expected_comment = ''
    for b in row_items:
        t = str(b['text'])
        if '评论' in t and ('：' in t or ':' in t):
            cm = re.split('[：:]', t, maxsplit=1)[1]
            cm = re.sub('(未达成|已达成).*$', '', cm).strip()
            if len(cm) >= 2:
                expected_comment = cm
                break
    fanclub_unmet = False
    for b in items:
        t = str(b.get('text', ''))
        if ('粉丝团' in t or '灯牌' in t) and b.get('cx', 0) < 870 and (row_top < b.get('cy', 0) < btn_cy - 8):
            done = any((('已达成' in str(o.get('text', '')) or '已加入' in str(o.get('text', ''))) and abs(o.get('cy', 0) - b['cy']) < 45 and (o.get('cx', 0) > 700) for o in items))
            if not done:
                fanclub_unmet = True
                break
    if '粉丝团' in btn_text and '已加入' not in btn_text and ('送出' not in btn_text):
        fanclub_unmet = True
    prize_raw = ''
    if kind == 'normal':
        for b in sorted(items, key=lambda x: x.get('cy', 9999)):
            t = str(b.get('text', ''))
            if '钻石' in t and b.get('cy', 9999) < 1340 and ('附赠' not in t) and ('礼包' not in t) and ('粉丝团' not in t):
                if '总' in t or not prize_raw:
                    prize_raw = t
                    if '总' in t:
                        break
        if not prize_raw:
            p_boxes = []
            for b in sorted(items, key=lambda x: (x.get('cy', 9999), x.get('cx', 0))):
                t = str(b.get('text', '')).strip()
                if not (b.get('cx', 0) >= 540 and 1080 < b.get('cy', 0) < 1350):
                    continue
                if parse_countdown_text(t) is not None or '后开奖' in t or '已参加' in t:
                    continue
                if any((k in t for k in ('个福袋', '附赠', '礼包', '参与', '福袋', '：', ':'))) or len(t) < 2:
                    continue
                p_boxes.append(t)
            if p_boxes:
                prize_raw = ' '.join(p_boxes[:2])
    else:
        prize_candidates = []
        for b in sorted(items, key=lambda x: (x.get('cy', 9999), x.get('cx', 0))):
            t = str(b.get('text', '')).strip()
            cy = b.get('cy', 0)
            if not 880 < cy < 1360:
                continue
            if parse_countdown_text(t) is not None or '后开奖' in t or '成功参与' in t:
                continue
            if any((k in t for k in ('福袋奖品', '免费购', '参与条件', '参与任务', '参考价值', '0元带走', '￥', '¥', '超级福袋', '狂欢季', '抽取奖品'))):
                continue
            if t in ('福袋', '超级福袋', '团购福袋') or not t:
                continue
            if len(t) < 2:
                continue
            prize_candidates.append(t)
        prize_raw = ' '.join(prize_candidates[:2])
    tasks = []
    for b in row_items:
        cy = b.get('cy', 0)
        row = next((r for r in tasks if abs(r['cy'] - cy) <= 25), None)
        if row is None:
            tasks.append({'cy': cy, 'parts': [(b.get('cx', 0), str(b.get('text', '')))]})
        else:
            row['parts'].append((b.get('cx', 0), str(b.get('text', ''))))
    for r in tasks:
        r['text'] = ' '.join((t for _, t in sorted(r['parts'])))
        done_boxes = [o for o in items if o.get('cx', 0) > 700 and abs(o.get('cy', 0) - r['cy']) < 40 and ('已达成' in str(o.get('text', '')) or '已加入' in str(o.get('text', '')))]
        unmet_boxes = [o for o in items if o.get('cx', 0) > 700 and abs(o.get('cy', 0) - r['cy']) < 40 and ('未达成' in str(o.get('text', '')))]
        r['done'] = bool(done_boxes) and (not bool(unmet_boxes))
        r['status'] = 'done' if r['done'] else 'unmet'
    watch_minutes = 0
    watch_remaining_sec = 0
    watch_unmet = False
    for r in tasks:
        t = r['text']
        if '看播' not in t and '观看' not in t:
            continue
        m_min = re.search('(?:看播|观看(?:直播)?|观看任务)\\D{0,4}(\\d{1,2})\\s*分钟', t)
        m_mmss = re.search('(?:还需|剩余)?(?:看播|观看)\\D{0,3}(\\d{1,2})\\s*[:：]\\s*(\\d{1,2})', t)
        if m_min:
            watch_minutes = max(watch_minutes, int(m_min.group(1)))
        if not r['done']:
            watch_unmet = True
            rem_s = 0
            if m_mmss:
                rem_s = int(m_mmss.group(1)) * 60 + int(m_mmss.group(2))
            elif m_min:
                rem_s = int(m_min.group(1)) * 60
            watch_remaining_sec = max(watch_remaining_sec, rem_s)
    btn_rem_s = extract_btn_watch_seconds(btn_text)
    if btn_rem_s:
        watch_remaining_sec = max(watch_remaining_sec, btn_rem_s)
        if '看播' in btn_text or '观看' in btn_text:
            watch_unmet = True
    joined_count = None
    prize_count = None
    total_diamonds = None
    for b in items:
        t = str(b.get('text', '')).replace(' ', '')
        cy = b.get('cy', 0)
        if cy >= 1560:
            continue
        if joined_count is None and '查看' not in t:
            mj = re.search('(\\d{1,6})人(?:已(?:参加|参与)|成功参与)', t)
            if mj:
                joined_count = int(mj.group(1))
        if prize_count is None and (not any((k in t for k in ('参与', '优惠', '已购', '实付', '已抢')))):
            mp = re.search('(\\d{1,5})个福袋', t) or re.search('共(\\d{1,4})份', t) or (re.search('(\\d{1,4})份$', t) if cy < 1350 else None)
            if mp:
                prize_count = int(mp.group(1))
    if not prize_count:
        mp_all = re.search('(\\d{1,5})个福袋', full)
        if mp_all:
            prize_count = int(mp_all.group(1))
    md_raw = re.search('(\\d+)\\s*钻石', prize_raw or '')
    if md_raw and '钻石' in (prize_raw or '') and ('粉丝团' not in (prize_raw or '')):
        total_diamonds = int(md_raw.group(1))
    if total_diamonds is None:
        d_cands = []
        for b in items:
            t = str(b.get('text', '')).replace(' ', '')
            if b.get('cy', 9999) < 1350 and '钻石' in t and (not any((k in t for k in ('附赠', '礼包', '粉丝团', '灯牌', '条件', '任务', '：', ':')))):
                md = re.search('(\\d+)钻石', t)
                if md:
                    d_cands.append((0 if '总' in t else 1, int(md.group(1))))
        if d_cands:
            d_cands.sort(key=lambda x: x[0])
            total_diamonds = d_cands[0][1]
    per_unit_diamond = round(float(total_diamonds) / float(prize_count), 1) if total_diamonds and prize_count else None
    if kind == 'tuangou':
        prize_class = 'tuangou'
    elif total_diamonds is not None and '钻石' in (prize_raw or ''):
        prize_class = 'diamond'
    else:
        clean_p = display_prize(prize_raw, kind)
        cn_chars = len(re.findall('[一-龥]', clean_p))
        prize_class = 'physical' if cn_chars >= 2 else 'unknown'
    return {'kind': kind, 'is_panel': True, 'is_centered': bool(button and button[2] < 1550), 'full_text': full, 'time_text': time_text, 'content_text': content_text, 'prize_raw': prize_raw, 'button': button, 'btn_text': btn_text, 'fanclub_unmet': fanclub_unmet, 'expected_comment': expected_comment, 'tasks_text': tasks_text, 'joined_count': joined_count, 'prize_count': prize_count, 'total_diamonds': total_diamonds, 'per_unit_diamond': per_unit_diamond, 'prize_class': prize_class, 'watch_minutes': watch_minutes, 'watch_remaining_sec': watch_remaining_sec, 'watch_unmet': watch_unmet, 'tasks': tasks}

def decide_fanclub_dialog(items):
    """对粉丝团确认区域做纯规则判定：先识别已加入，仅限1抖币确认（没识别到金额证据一律不确认）；绝不把背景奖品当费用。"""
    full = ''.join((b.get('text', '') for b in items))
    if '已加入粉丝团' in full or ('粉丝团' in full and '已达成' in full):
        return {'action': 'already_joined', 'reason': full}
    refuse_words = ('充值', '余额不足', '微信支付', '支付宝', '绑定银行卡', '实名认证', '购买抖币', '立即支付', '确认支付', '开通会员')
    hit_refuse = [w for w in refuse_words if w in full]
    if hit_refuse:
        return {'action': 'refuse', 'reason': '弹窗涉及现金充值/支付/会员：' + ','.join(hit_refuse) + ' | ' + full}
    if re.search('(?:充值|支付|付款|应付|实付)\\D{0,5}\\d+(?:\\.\\d+)?\\s*元', full):
        return {'action': 'refuse', 'reason': '弹窗涉及现金人民币支付：' + full}
    # 金额识别前先去掉空白，防 OCR 把“1 抖 币”读成带空格文本导致匹配不到
    full_compact = re.sub('\\s+', '', full)
    amounts = [int(n) for n in re.findall('(\\d+)抖币', full_compact)]
    amounts += [int(n) for n in re.findall('(?:消耗|支付|花费|扣费)\\D{0,3}(\\d+)钻', full_compact)]
    for b in items:
        t = str(b.get('text', ''))
        if any((k in t for k in ('总', '奖池', '奖品', '价值', '抽取', '份', '福袋', '个'))):
            continue
        t_compact = re.sub('\\s+', '', t)
        for n in re.findall('(\\d+)钻(?:石)?', t_compact):
            amounts.append(int(n))
    if amounts and max(amounts) > 1:
        return {'action': 'refuse', 'reason': f'弹窗金额超过1抖币（识别到{amounts}）：{full}'}
    candidates = []
    for b in items:
        t = b.get('text', '')
        if '已加入' in t or '已达成' in t or '规则' in t or ('说明' in t):
            continue
        matched = False
        for kw in ('确认加入', '立即加入', '确认点亮', '立即点亮', '加入粉丝团', '支付1抖币', '点亮灯牌'):
            if kw in t:
                candidates.append((0 if kw != '支付1抖币' else 1, b))
                matched = True
                break
        if not matched and t.strip() in ('1抖币', '确认'):
            candidates.append((2, b))
    if candidates:
        if not amounts:
            return {'action': 'refuse', 'reason': '弹窗未识别到明确的1抖币/1钻石金额证据，按安全策略不确认：' + full}
        candidates.sort(key=lambda pair: (pair[0], -pair[1]['cy']))
        b = candidates[0][1]
        return {'action': 'confirm', 'x': int(b['cx']), 'y': int(b['cy']), 'text': b['text'], 'full': full}
    if '赠送' in full and ('小心心' in full or '大啤酒' in full or '我的余额' in full):
        return {'action': 'close_only', 'reason': '弹出的是送礼面板，按用户要求不通过送礼按钮加入'}
    return {'action': 'none', 'reason': full}


def forbidden_word_hit_at_point(boxes, px, py, forbidden_words, pad=24):
    """落点安全判定：某文字框文本命中禁词，且落点落在该文字框外扩 pad 像素的矩形内 → 返回 (命中词, 文字框)。

    与“窗口里出现禁词就拦”的区别：中奖/团购弹窗正文合法含有“立即购买/开心收下/立即提现”，
    真正要防的是落点压在这些禁词按钮上；按文字框坐标判断，同一弹窗里的 X / 我知道了 仍可正常点击。
    """
    try:
        px = float(px)
        py = float(py)
    except (TypeError, ValueError):
        return None
    words = [w for w in (forbidden_words or []) if w]
    if not words:
        return None
    for b in boxes or []:
        try:
            text = str(b.get('text') or '')
            if not text:
                continue
            hit = next((w for w in words if w in text), None)
            if not hit:
                continue
            x1 = float(b.get('x1', b.get('cx'))) - pad
            y1 = float(b.get('y1', b.get('cy'))) - pad
            x2 = float(b.get('x2', b.get('cx'))) + pad
            y2 = float(b.get('y2', b.get('cy'))) + pad
        except (TypeError, ValueError):
            continue
        if x1 <= px <= x2 and y1 <= py <= y2:
            return hit, b
    return None

