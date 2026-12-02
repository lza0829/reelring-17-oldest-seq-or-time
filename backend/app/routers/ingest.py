from __future__ import annotations
from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel
from app.db import db
from app.services.ring import CoverFaultInjected, CoverRejected, push_frame

router = APIRouter(tags=["采集"])


class PushIn(BaseModel):
    camera_id: int


@router.post("/采集/送帧")
def push(body: PushIn, request: Request):
    # 走查/比较脚本的掐断开关：cover_after_obsolete = 作废已落、新段未落时失败回退。
    fault = request.headers.get("x-reelring-fault")
    try:
        with db() as conn:
            return push_frame(conn, body.camera_id, fault=fault)
    except CoverFaultInjected as exc:
        # 异常已穿透 db() 上下文，事务已回退；这里只把回退结果如实报给调用方。
        raise HTTPException(status_code=500, detail=f"盖中失败并已回退：{exc}") from exc
    except CoverRejected:
        # 并列/无法判先后导致的“本次不盖”不是“卡满按停录”，机位保持录制中。
        raise
    except HTTPException as e:
        if e.status_code == 409 and "卡满" in str(e.detail):
            with db() as conn:
                conn.execute("UPDATE cameras SET rec_state='停录' WHERE id=?", (body.camera_id,))
        raise
