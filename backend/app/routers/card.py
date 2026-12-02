from __future__ import annotations
from fastapi import APIRouter, HTTPException
from pydantic import BaseModel
from app.db import db
from app.services.common import row_dict
from app.services.ring import normalize_oldest_by

router = APIRouter(tags=["卡面"])


@router.get("/卡面")
def cards():
    with db() as conn:
        rows = conn.execute(
            """SELECT m.*, c.name AS camera_name, c.rec_state,
                      (SELECT COUNT(*) FROM segments s
                       WHERE s.camera_id=m.camera_id AND s.state='已封口') AS sealed,
                      (SELECT COUNT(*) FROM segments s
                       WHERE s.camera_id=m.camera_id AND s.state='写入中') AS writing,
                      (SELECT COUNT(*) FROM segments s
                       WHERE s.camera_id=m.camera_id AND s.state='空洞') AS holes
               FROM media_cards m JOIN cameras c ON c.id=m.camera_id
               ORDER BY m.id"""
        ).fetchall()
        return [row_dict(r) for r in rows]


class RuleIn(BaseModel):
    frames_per_seg: int
    full_policy: str
    # 最旧比较：'序号'（序号最小先盖）或 '封口时间'（封口最早先盖）。
    # 不传则保持现值，兼容只改帧数/策略的旧调用。
    oldest_by: str | None = None


@router.get("/环规")
def get_rules():
    with db() as conn:
        return row_dict(conn.execute("SELECT * FROM ring_rules WHERE id=1").fetchone())


@router.post("/环规")
def save_rules(body: RuleIn):
    if body.frames_per_seg < 2 or body.frames_per_seg > 30:
        raise HTTPException(400, "每段帧数要在 2 到 30")
    if body.full_policy not in ("覆盖最旧", "停录"):
        raise HTTPException(400, "卡满策略只能是覆盖最旧或停录")
    mode = normalize_oldest_by(body.oldest_by) if body.oldest_by is not None else None
    with db() as conn:
        if mode is None:
            conn.execute(
                "UPDATE ring_rules SET frames_per_seg=?, full_policy=? WHERE id=1",
                (body.frames_per_seg, body.full_policy),
            )
        else:
            conn.execute(
                "UPDATE ring_rules SET frames_per_seg=?, full_policy=?, oldest_by=? WHERE id=1",
                (body.frames_per_seg, body.full_policy, mode),
            )
        return row_dict(conn.execute("SELECT * FROM ring_rules WHERE id=1").fetchone())
