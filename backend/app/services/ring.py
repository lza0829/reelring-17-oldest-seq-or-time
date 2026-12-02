from __future__ import annotations
from datetime import datetime

from fastapi import HTTPException

from app.services.common import now_iso, row_dict

# 「最旧」只听一种比较。整张单里比较放在哪不写——这里落在环规 ring_rules.oldest_by，
# 全局只认当前这一种，连续盖两次、冷启动后都沿同一种。
MODE_BY_SEQ = "序号"        # 听序号：序号最小的那段最旧，哪怕它封口更晚
MODE_BY_TIME = "封口时间"  # 听封口时间：封得最早的那段最旧，哪怕序号更大

_MODE_ALIASES = {
    "序号": MODE_BY_SEQ,
    "按序号": MODE_BY_SEQ,
    "seq": MODE_BY_SEQ,
    "sequence": MODE_BY_SEQ,
    "by_seq": MODE_BY_SEQ,
    "seq_asc": MODE_BY_SEQ,
    "封口时间": MODE_BY_TIME,
    "按封口时间": MODE_BY_TIME,
    "时间": MODE_BY_TIME,
    "sealed_at": MODE_BY_TIME,
    "sealed-time": MODE_BY_TIME,
    "by_time": MODE_BY_TIME,
    "time": MODE_BY_TIME,
}

FAULT_CUT_AFTER_OBSOLETE = "cover_after_obsolete"
_FAULT_ALIASES = {
    FAULT_CUT_AFTER_OBSOLETE,
    "cover-mid",
    "盖中掐断",
    "盖中失败",
}


def normalize_oldest_by(value) -> str:
    """把环规里的比较设置归一到两个 canonical 值；非法值 400。"""
    if value is None:
        return MODE_BY_SEQ
    raw = str(value).strip()
    if raw in _MODE_ALIASES:
        return _MODE_ALIASES[raw]
    low = raw.lower()
    if low in _MODE_ALIASES:
        return _MODE_ALIASES[low]
    raise HTTPException(400, "最旧比较只能是「序号」或「封口时间」")


def normalize_fault(value) -> str | None:
    if not value:
        return None
    raw = str(value).strip()
    if raw in _FAULT_ALIASES or raw.lower() in _FAULT_ALIASES:
        return FAULT_CUT_AFTER_OBSOLETE
    return None


def parse_iso(value):
    """解析片段册里的 ISO 封口时间；读不出来返回 None（调用方决定拒盖）。"""
    if not value:
        return None
    try:
        return datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None


class CoverRejected(HTTPException):
    """卡满但本次不盖（封口时间并列 / 无法判先后 / 没有候选）。

    状态码 409，但 detail 刻意不带“卡满，按停录停下”那种语义，采集路由
    不会因此把机位连带停录——这次只是不盖，机位继续录制，等下一趟。
    """

    def __init__(self, detail: str):
        super().__init__(status_code=409, detail=detail)


class CoverFaultInjected(RuntimeError):
    """走查/比较脚本的掐断点：被盖段已作废、新段还没落上时主动失败。

    必须让它穿透路由里的 ``with db()`` 上下文，sqlite 事务才会回退，
    外部观察到的就是“两段都还是已封口、索引都还已提交”。
    """


def rules(conn):
    return conn.execute("SELECT * FROM ring_rules WHERE id=1").fetchone()


def camera(conn, camera_id: int):
    row = conn.execute("SELECT * FROM cameras WHERE id=?", (camera_id,)).fetchone()
    if not row:
        raise HTTPException(404, "机位不存在")
    return row


def card_for(conn, camera_id: int):
    row = conn.execute("SELECT * FROM media_cards WHERE camera_id=?", (camera_id,)).fetchone()
    if not row:
        raise HTTPException(404, "这台机位没有卡")
    return row


def open_segment(conn, camera_id: int):
    return conn.execute(
        "SELECT * FROM segments WHERE camera_id=? AND state='写入中' ORDER BY id DESC LIMIT 1",
        (camera_id,),
    ).fetchone()


def _next_seq(conn, camera_id: int) -> int:
    row = conn.execute(
        "SELECT COALESCE(MAX(seq),0)+1 AS n FROM segments WHERE camera_id=?",
        (camera_id,),
    ).fetchone()
    return int(row["n"])


def oldest_mode(conn, rule_row=None) -> str:
    rule_row = rule_row or rules(conn)
    try:
        raw = rule_row["oldest_by"]
    except (IndexError, KeyError):
        raw = None
    return normalize_oldest_by(raw)


def choose_victim(conn, camera_id: int, mode: str):
    """在同一夹具（同一机位、state='已封口'）里挑唯一的被盖段。

    严格按 camera_id 过滤：前挡永远看不到后挡的段，后挡封得再早也不会
    被前挡盖掉。只听传入的那一种比较，不混第二种排序。
    """
    if mode == MODE_BY_TIME:
        rows = conn.execute(
            """SELECT * FROM segments
               WHERE camera_id=? AND state='已封口'
               ORDER BY sealed_at ASC, id ASC""",
            (camera_id,),
        ).fetchall()
        if not rows:
            raise CoverRejected("前挡卡满但没有可覆盖的封口片段，本次不盖")
        dated = []
        for r in rows:
            ts = parse_iso(r["sealed_at"])
            if ts is None:
                # 片段册读不到封口时间时，不许退回去只靠序号猜谁更早。
                raise CoverRejected(
                    f"片段 seq={r['seq']} 读不到封口时间，无法按时间判最旧，本次不盖"
                )
            dated.append((ts, r))
        earliest = min(ts for ts, _ in dated)
        winners = [r for ts, r in dated if ts == earliest]
        if len(winners) > 1:
            seqs = "、".join(str(r["seq"]) for r in winners)
            raise CoverRejected(
                f"封口时间分不出先后（序号 {seqs} 的片段同一时刻封口），"
                "这次不盖，两边都不许猜一段"
            )
        return winners[0]

    # 听序号：序号最小者就是最旧，哪怕它的 sealed_at 反而更晚。
    # id 仅用于序号完全相同这种异常夹具的确定性兜底，不引入时间比较。
    return conn.execute(
        """SELECT * FROM segments
           WHERE camera_id=? AND state='已封口'
           ORDER BY seq ASC, id ASC LIMIT 1""",
        (camera_id,),
    ).fetchone()


def mark_victim_obsolete(conn, victim) -> None:
    """把被盖段及其已提交索引行置废（与新段插入在同一事务里）。"""
    ts = now_iso()
    conn.execute(
        "UPDATE segments SET state='已覆盖', index_state='作废' WHERE id=?",
        (victim["id"],),
    )
    conn.execute(
        "UPDATE index_lines SET state='作废', at=? WHERE segment_id=? AND state='已提交'",
        (ts, victim["id"]),
    )


def alloc_slot(conn, camera_id: int, fault: str | None = None) -> int:
    """给新段找槽：先找空槽；卡满且策略为覆盖最旧时，按当前唯一比较挑旧段。

    返回被复用的槽号。覆盖的“作废标记”在此完成；fault 掐断点就位于
    作废之后、新段插入之前——异常向外抛，由 db() 事务回退。
    """
    card = card_for(conn, camera_id)
    rule = rules(conn)
    occupied = conn.execute(
        "SELECT slot_no FROM segments WHERE camera_id=? AND state IN ('写入中','已封口')",
        (camera_id,),
    ).fetchall()
    used = {int(r["slot_no"]) for r in occupied}
    for n in range(int(card["slot_count"])):
        if n not in used:
            return n
    if rule["full_policy"] != "覆盖最旧":
        raise HTTPException(409, "卡满，按停录停下")

    mode = oldest_mode(conn, rule)
    victim = choose_victim(conn, camera_id, mode)
    if victim is None:
        raise CoverRejected("卡满但没有可覆盖的封口片段，本次不盖")
    mark_victim_obsolete(conn, victim)

    if normalize_fault(fault) == FAULT_CUT_AFTER_OBSOLETE:
        raise CoverFaultInjected(
            f"被盖段 seq={victim['seq']}（id={victim['id']}，槽 {victim['slot_no']}）"
            "已置为已覆盖、索引已作废，而新来的段还没落上；在此掐断，整笔覆盖回退"
        )
    return int(victim["slot_no"])


def start_rec(conn, camera_id: int):
    camera(conn, camera_id)
    conn.execute("UPDATE cameras SET rec_state='录制中' WHERE id=?", (camera_id,))
    return row_dict(camera(conn, camera_id))


def stop_rec(conn, camera_id: int):
    camera(conn, camera_id)
    conn.execute("UPDATE cameras SET rec_state='停录' WHERE id=?", (camera_id,))
    return row_dict(camera(conn, camera_id))


def push_frame(conn, camera_id: int, fault: str | None = None):
    cam = camera(conn, camera_id)
    if cam["rec_state"] != "录制中":
        raise HTTPException(409, "机位未在录制")
    rule = rules(conn)
    seg = open_segment(conn, camera_id)
    if not seg:
        slot = alloc_slot(conn, camera_id, fault=fault)
        cur = conn.execute(
            """INSERT INTO segments(camera_id, slot_no, seq, state, frames, index_state, opened_at)
               VALUES (?,?,?,'写入中',0,'未提交',?)""",
            (camera_id, slot, _next_seq(conn, camera_id), now_iso()),
        )
        conn.execute(
            "INSERT INTO index_lines(segment_id, state, at) VALUES (?,?,?)",
            (cur.lastrowid, "未提交", now_iso()),
        )
        seg = conn.execute("SELECT * FROM segments WHERE id=?", (cur.lastrowid,)).fetchone()
    frames = int(seg["frames"]) + 1
    if frames >= int(rule["frames_per_seg"]):
        conn.execute(
            """UPDATE segments
               SET frames=?, state='已封口', index_state='已提交', sealed_at=?
               WHERE id=?""",
            (frames, now_iso(), seg["id"]),
        )
        conn.execute(
            "UPDATE index_lines SET state='已提交', at=? WHERE segment_id=? AND state='未提交'",
            (now_iso(), seg["id"]),
        )
    else:
        conn.execute("UPDATE segments SET frames=? WHERE id=?", (frames, seg["id"]))
    return row_dict(conn.execute("SELECT * FROM segments WHERE id=?", (seg["id"],)).fetchone())


def power_cut(conn, camera_id: int):
    camera(conn, camera_id)
    seg = open_segment(conn, camera_id)
    if seg:
        conn.execute("UPDATE segments SET state='空洞' WHERE id=?", (seg["id"],))
        conn.execute("UPDATE cameras SET rec_state='停录' WHERE id=?", (camera_id,))
        result = "在写片段变成空洞，索引仍未提交"
        seg_id = seg["id"]
    else:
        result = "没有在写片段"
        seg_id = None
    cur = conn.execute(
        "INSERT INTO power_cuts(camera_id, segment_id, result, at) VALUES (?,?,?,?)",
        (camera_id, seg_id, result, now_iso()),
    )
    return row_dict(conn.execute("SELECT * FROM power_cuts WHERE id=?", (cur.lastrowid,)).fetchone())


def ring_face(conn, camera_id: int):
    card = card_for(conn, camera_id)
    segs = conn.execute(
        """SELECT * FROM segments
           WHERE camera_id=? AND state IN ('写入中','已封口','空洞')
           ORDER BY id DESC""",
        (camera_id,),
    ).fetchall()
    by_slot = {}
    for s in segs:
        by_slot.setdefault(int(s["slot_no"]), s)
    slots = []
    for n in range(int(card["slot_count"])):
        s = by_slot.get(n)
        slots.append(
            {
                "slot_no": n,
                "state": s["state"] if s else "空",
                "seq": s["seq"] if s else None,
                "frames": s["frames"] if s else 0,
                "index_state": s["index_state"] if s else None,
                "sealed_at": s["sealed_at"] if s else None,
                "segment_id": s["id"] if s else None,
            }
        )
    return {
        "camera": row_dict(camera(conn, camera_id)),
        "card": row_dict(card),
        "rules": row_dict(rules(conn)),
        "slots": slots,
    }
