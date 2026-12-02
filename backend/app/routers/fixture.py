from __future__ import annotations

from fastapi import APIRouter
from pydantic import BaseModel

from app.db import db
from app.services.fixture import SCENARIOS, align_front_sealed_times, stage_scenario

router = APIRouter(tags=["摆夹具"])


class StageIn(BaseModel):
    scenario: str


class AlignIn(BaseModel):
    camera_id: int = 1


@router.get("/夹具/场景")
def list_scenarios():
    return {"scenarios": list(SCENARIOS), "default": "twist35"}


@router.post("/夹具/布置")
def stage(body: StageIn):
    with db() as conn:
        result = stage_scenario(conn, body.scenario)
        return {"ok": True, **result}


@router.post("/夹具/对齐封口时间")
def align_times(body: AlignIn):
    with db() as conn:
        return {"ok": True, **align_front_sealed_times(conn, body.camera_id)}
