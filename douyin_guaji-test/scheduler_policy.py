# -*- coding: utf-8 -*-
"""纯调度决策函数：不碰 ADB、不截图、不改任何状态。

把原先散落在主循环各出口处的切房/锁房判断收口到这一个文件，
保证“有 pending 绝不主动切房”“同房配额与驻留上限判定只有一处定义”。
"""


def can_start_new_candidate(joins=0, dwell_sec=0.0, max_joins=2, max_dwell_min=15):
    """能否在当前房间主动开始一个新候选的参与（不含历史已参与补登记）。"""
    max_joins = int(max_joins or 0)
    max_dwell_min = float(max_dwell_min or 0)
    if max_joins > 0 and int(joins or 0) >= max_joins:
        return False, '已达同房间参与上限（%d/%d 次）' % (int(joins or 0), max_joins)
    if max_dwell_min > 0 and float(dwell_sec or 0) >= max_dwell_min * 60:
        return False, '已达同房间驻留上限（%g 分钟）' % max_dwell_min
    return True, ''


def should_leave_room(pending_count=0, joins=0, dwell_sec=0.0, max_joins=2, max_dwell_min=15,
                      elapsed_no_fudai=0.0, switch_wait=60.0, max_sw=0, swipe_times=0):
    """是否应当离开当前房间去刷新房。返回 (leave: bool, reason: str)。

    铁律（不可被任何参数绕过）：
      只要 pending_count > 0（手头还有待开奖福袋），一律返回 False，
      彻底杜绝“刚参与/刚登记 pending 就因为配额满而切走”。
    """
    if int(pending_count or 0) > 0:
        return False, ''
    ok_cand, reason = can_start_new_candidate(joins, dwell_sec, max_joins, max_dwell_min)
    if not ok_cand:
        return True, reason
    max_sw = int(max_sw or 0)
    can_sw = max_sw <= 0 or int(swipe_times or 0) < max_sw
    if float(elapsed_no_fudai or 0) >= float(switch_wait or 0) and can_sw:
        return True, '同一房间超过 %d 秒无新参与' % int(elapsed_no_fudai or 0)
    if float(elapsed_no_fudai or 0) >= float(switch_wait or 0) and not can_sw:
        return False, '已达 session 切房上限'
    return False, ''


def can_open_candidate_during_pending(min_draw_left_sec, guard_sec=45, joins=0, dwell_sec=0.0,
                                      max_joins=2, max_dwell_min=15):
    """等待 pending 开奖期间能否去点开另一个新福袋评估。"""
    if min_draw_left_sec is not None and float(min_draw_left_sec) < float(guard_sec):
        return False, '待开奖临近（剩余不足 %d 秒），不再点开新福袋评估' % int(guard_sec)
    return can_start_new_candidate(joins, dwell_sec, max_joins, max_dwell_min)
