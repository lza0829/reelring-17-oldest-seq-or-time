from __future__ import annotations

from datetime import datetime, timedelta, timezone

from fastapi import HTTPException

from app.services.common import now_iso

# 工单里的 canonical 拧序夹具：前挡序号 3（封得晚）与序号 5（封得早）。
SCENARIOS = ("twist35", "tie35", "single3", "baseline")


def _iso(dt: datetime) -> str:
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


def _relative_times() -> dict[str, str]:
    """所有夹具时间都摆在“现在”之前，且拉开足够间距。

    这样不管走查在什么真实时钟下跑，新段封口时间（=当下）都晚于两段
    旧夹具，连续第二次按时间比较时才会挑中剩下的那段旧段，而不是新段。
    """
    now = datetime.now(timezone.utc)
    return {
        "rear_early": _iso(now - timedelta(hours=6)),  # 后挡：比前挡两段都早
        "seq5_early": _iso(now - timedelta(hours=4)),  # 序号 5 更大 -> 封得更早
        "seq3_late": _iso(now - timedelta(hours=2)),   # 序号 3 更小 -> 封得更晚
        "tie": _iso(now - timedelta(hours=3)),         # 两段同一时刻
    }


def _wipe(conn) -> None:
    # 外键开启，按依赖顺序清场；显式 id 由下面的插入指定。
    conn.execute("DELETE FROM index_lines")
    conn.execute("DELETE FROM power_cuts")
    conn.execute("DELETE FROM segments")
    conn.execute("DELETE FROM media_cards")
    conn.execute("DELETE FROM cameras")


def _add_camera(conn, cid: int, name: str, mount: str) -> None:
    conn.execute(
        "INSERT INTO cameras(id, name, mount, rec_state) VALUES (?,?,?,'停录')",
        (cid, name, mount),
    )


def _add_card(conn, cid: int, label: str, slot_count: int) -> None:
    conn.execute(
        "INSERT INTO media_cards(camera_id, label, slot_count) VALUES (?,?,?)",
        (cid, label, slot_count),
    )


def _add_sealed_segment(conn, cid: int, slot_no: int, seq: int, sealed_at: str,
                        frames: int = 4) -> int:
    sealed_dt = datetime.fromisoformat(sealed_at.replace("Z", "+00:00"))
    opened_at = _iso(sealed_dt - timedelta(minutes=4))
    cur = conn.execute(
        """INSERT INTO segments(camera_id, slot_no, seq, state, frames, index_state,
                                opened_at, sealed_at)
           VALUES (?,?,?,'已封口',?,'已提交',?,?)""",
        (cid, slot_no, seq, frames, opened_at, sealed_at),
    )
    sid = int(cur.lastrowid)
    conn.execute(
        "INSERT INTO index_lines(segment_id, state, at) VALUES (?, '已提交', ?)",
        (sid, sealed_at),
    )
    return sid


def stage_scenario(conn, scenario: str) -> dict:
    """把页面走查需要的夹具一次性摆好（清场后重建两台机位）。"""
    if scenario not in SCENARIOS:
        raise HTTPException(400, f"未知夹具场景：{scenario}（可选 {', '.join(SCENARIOS)}）")

    t = _relative_times()
    _wipe(conn)

    # 环规行保留用户当前选择；若库是空的（理论上 seed 已建），补一行默认。
    conn.execute(
        """INSERT OR IGNORE INTO ring_rules(id, frames_per_seg, full_policy, oldest_by)
           VALUES (1, 4, '覆盖最旧', '序号')"""
    )

    _add_camera(conn, 1, "前挡", "前风挡")
    _add_camera(conn, 2, "后挡", "后风挡")
    _add_card(conn, 2, "后卡", 4)
    rear_id = _add_sealed_segment(conn, 2, 0, 1, t["rear_early"])

    if scenario == "twist35":
        # 主走查：前挡卡 2 槽已满；序号 3 封得晚（槽0），序号 5 封得早（槽1）。
        _add_card(conn, 1, "前卡", 2)
        s3 = _add_sealed_segment(conn, 1, 0, 3, t["seq3_late"])
        s5 = _add_sealed_segment(conn, 1, 1, 5, t["seq5_early"])
        front_ids = [s3, s5]
    elif scenario == "tie35":
        # 同时刻：两段封口时间完全相同，时间比较必须拒盖。
        _add_card(conn, 1, "前卡", 2)
        s3 = _add_sealed_segment(conn, 1, 0, 3, t["tie"])
        s5 = _add_sealed_segment(conn, 1, 1, 5, t["tie"])
        front_ids = [s3, s5]
    elif scenario == "single3":
        # 只有序号 3 一段、卡只有 1 槽；后挡仍有更早的段，不许跨机位凑。
        _add_card(conn, 1, "前卡", 1)
        s3 = _add_sealed_segment(conn, 1, 0, 3, t["seq3_late"])
        front_ids = [s3]
    else:  # baseline：回到最初种子的样子
        _add_card(conn, 1, "前卡", 6)
        s1 = _add_sealed_segment(conn, 1, 0, 1, "2026-12-01T01:04:00Z")
        s2 = _add_sealed_segment(conn, 1, 1, 2, "2026-12-01T01:08:00Z")
        # 基线里后挡没有片段，撤掉刚摆的后挡段与索引，保持与 seed 一致。
        conn.execute("DELETE FROM index_lines WHERE segment_id=?", (rear_id,))
        conn.execute("DELETE FROM segments WHERE id=?", (rear_id,))
        front_ids = [s1, s2]

    return {
        "scenario": scenario,
        "front_segment_ids": front_ids,
        "rear_segment_ids": [rear_id] if scenario != "baseline" else [],
        "times": t,
    }


def align_front_sealed_times(conn, camera_id: int = 1) -> dict:
    """把指定机位所有已封口片段的封口时间改成同一时刻（走查“改成同一时刻再送”）。

    同步把对应已提交索引行的时间对齐，保证片段册封口列与索引页时间对得上。
    """
    stamp = now_iso()
    rows = conn.execute(
        "SELECT id FROM segments WHERE camera_id=? AND state='已封口'",
        (camera_id,),
    ).fetchall()
    ids = [int(r["id"]) for r in rows]
    for sid in ids:
        conn.execute("UPDATE segments SET sealed_at=? WHERE id=?", (stamp, sid))
        conn.execute(
            "UPDATE index_lines SET at=? WHERE segment_id=? AND state='已提交'",
            (stamp, sid),
        )
    return {"camera_id": camera_id, "aligned_at": stamp, "segment_ids": ids}
