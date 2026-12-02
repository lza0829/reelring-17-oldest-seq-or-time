#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
环录匣（reelring）「卡满盖最旧」比较脚本
=========================================

这张单只问一件事：前挡卡满、再来一帧时，盖掉的是哪一段旧段。
序号和封口时间被故意拧开（序号更大的封得更早），因此「最旧」必须只听
一种比较：

  * 听序号（oldest_by=序号）    -> 盖序号最小的那段，哪怕它封得更晚；
  * 听封口时间（oldest_by=封口时间）-> 盖封口最早的那段，哪怕序号更大。

本脚本覆盖工单要求的四条断言：
  1. 被盖序号对拍      —— 用片段册里读到的 seq / sealed_at 独立算期望，
                          与 API/圆盘/索引里实际被盖的序号对拍；两种比较
                          在同一拧序夹具下必须盖不同序号（3 vs 5）。
  2. 后挡更早保全      —— 后挡有封得更早的段，前挡任何一次覆盖都不得
                          动后挡；前挡只剩序号 3 一段时也不拿后挡来凑。
  3. 同时刻拒盖         —— 时间比较下两段封口时间分不出先后，本次不盖，
                          两边都不许猜；机位保持录制中，状态全部不变。
  4. 盖中失败回退       —— 在「被盖段已作废、新段还没落上」的掐断点注入
                          失败，事务回退后 3/5 都还是已封口、索引都已提交；
                          随后不带故障重送可以正常盖对。

另含：连续两次覆盖沿同一种比较挑剩下的旧段；后端关掉再开（冷启动）后
谁被盖、谁还封着、比较设置都一致；片段册必须能读到每段封口时间。

用法：
  # 自带临时库、自动拉起后端（推荐，需要 backend/requirements.txt 的依赖）
  /tmp/reelring-venv/bin/python scripts/compare_cover.py
  # 或用仓库自带的跑法（会建 /tmp/reelring-venv 并装依赖）
  bash scripts/run_compare.sh
  # 对着已经在跑的栈（docker compose 的 api 在 12600）
  python3 scripts/compare_cover.py --base-url http://127.0.0.1:12600

脚本只用标准库；起服务时用当前解释器执行 `python -m uvicorn app.main:app`，
所以请用装好 fastapi/uvicorn 的解释器运行（run_compare.sh 会处理）。
"""
from __future__ import annotations

import argparse
import json
import os
import socket
import sqlite3
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
BACKEND_DIR = REPO_ROOT / "backend"

MODE_SEQ = "序号"
MODE_TIME = "封口时间"
FAULT_CUT = "cover_after_obsolete"

# 工单里的 canonical 拧序夹具：前挡两段序号 3 / 5。
SEQ_LATE = 3   # 序号小，但封得晚
SEQ_EARLY = 5  # 序号大，但封得早


# --------------------------------------------------------------------------- #
# 极简 HTTP 客户端（标准库）
# --------------------------------------------------------------------------- #
def http_call(method: str, base: str, path: str, body=None, headers=None, timeout=20):
    url = base.rstrip("/") + urllib.parse.quote(path, safe="/?=&:%")
    hdrs = {"Content-Type": "application/json; charset=utf-8"}
    if headers:
        hdrs.update(headers)
    data = None
    if body is not None:
        data = json.dumps(body, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(url, data=data, headers=hdrs, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            text = resp.read().decode("utf-8")
            try:
                parsed = json.loads(text) if text else None
            except json.JSONDecodeError:
                parsed = {"raw": text}
            return resp.status, parsed
    except urllib.error.HTTPError as exc:
        text = exc.read().decode("utf-8", errors="replace")
        try:
            parsed = json.loads(text) if text else None
        except json.JSONDecodeError:
            parsed = {"raw": text}
        return exc.code, parsed


def parse_ts(value):
    if not value:
        return None
    try:
        return datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None


# --------------------------------------------------------------------------- #
# 结果记录
# --------------------------------------------------------------------------- #
class Report:
    def __init__(self):
        self.passed = 0
        self.failed: list[tuple[str, str]] = []
        self.skipped: list[str] = []

    def check(self, name: str, ok: bool, detail: str = "") -> bool:
        if ok:
            self.passed += 1
            print(f"  ✅ {name}")
        else:
            self.failed.append((name, detail))
            print(f"  ❌ {name}\n       └─ {detail}")
        return bool(ok)

    def skip(self, name: str, why: str):
        self.skipped.append((name, why))
        print(f"  ⏭️  {name}（跳过：{why}）")

    def section(self, title: str):
        print(f"\n{'=' * 72}\n{title}\n{'=' * 72}")


# --------------------------------------------------------------------------- #
# 被测服务：可自拉自灭，也可指向外部 BASE_URL
# --------------------------------------------------------------------------- #
class Server:
    def __init__(self, base_url: str | None, db_path: Path | None, port: int | None):
        self.external = base_url is not None
        self.base = base_url or f"http://127.0.0.1:{port}"
        self.db_path = db_path
        self.port = port
        self.proc: subprocess.Popen | None = None
        self.log_handle = None
        self.log_path: Path | None = None

    @staticmethod
    def free_port() -> int:
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        try:
            sock.bind(("127.0.0.1", 0))
            return int(sock.getsockname()[1])
        finally:
            sock.close()

    def start(self):
        if self.external:
            self._wait_health()
            return
        assert self.db_path is not None
        self.log_path = self.db_path.parent / "uvicorn.log"
        self.log_handle = open(self.log_path, "ab", buffering=0)
        env = os.environ.copy()
        env["REELRING_DB"] = str(self.db_path)
        self.proc = subprocess.Popen(
            [sys.executable, "-m", "uvicorn", "app.main:app",
             "--host", "127.0.0.1", "--port", str(self.port)],
            cwd=str(BACKEND_DIR), env=env,
            stdout=self.log_handle, stderr=subprocess.STDOUT,
        )
        self._wait_health()

    def _wait_health(self, timeout: float = 40.0):
        deadline = time.time() + timeout
        last_err = ""
        while time.time() < deadline:
            if self.proc is not None and self.proc.poll() is not None:
                log_tail = self._log_tail()
                raise RuntimeError(f"后端进程提前退出 code={self.proc.returncode}\n{log_tail}")
            try:
                status, data = http_call("GET", self.base, "/api/健康", timeout=5)
                if status == 200 and isinstance(data, dict) and data.get("状态") == "正常":
                    return
                last_err = f"health status={status} data={data}"
            except Exception as exc:  # 连接还没起来
                last_err = str(exc)
            time.sleep(0.4)
        raise RuntimeError(f"后端健康检查超时：{last_err}\n{self._log_tail()}")

    def _log_tail(self) -> str:
        if self.log_path and self.log_path.exists():
            try:
                return self.log_path.read_text(errors="replace")[-3000:]
            except OSError:
                return ""
        return ""

    def stop(self):
        if self.proc is None:
            if self.log_handle:
                self.log_handle.close()
            return
        self.proc.terminate()
        try:
            self.proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            self.proc.kill()
            self.proc.wait(timeout=5)
        self.proc = None
        if self.log_handle:
            self.log_handle.close()
            self.log_handle = None

    def restart(self):
        if self.external:
            return False
        self.stop()
        time.sleep(0.8)
        self.start()
        return True


# --------------------------------------------------------------------------- #
# 夹具布置：优先走页面同款 HTTP 夹具接口；旧版后端没有该接口时直接写库
# --------------------------------------------------------------------------- #
def _relative_fixture_times():
    now = datetime.now(timezone.utc)
    iso = lambda dt: dt.strftime("%Y-%m-%dT%H:%M:%SZ")  # noqa: E731
    return {
        "rear_early": iso(now - timedelta(hours=6)),   # 后挡：比两段都早
        "seq5_early": iso(now - timedelta(hours=4)),   # 序号 5 大 -> 封得早
        "seq3_late": iso(now - timedelta(hours=2)),    # 序号 3 小 -> 封得晚
        "tie": iso(now - timedelta(hours=3)),           # 同一时刻
    }


def sqlite_stage(db_path: Path, scenario: str):
    """直接在临时库里摆夹具（不依赖夹具 HTTP 接口，便于对旧实现跑红）。"""
    t = _relative_fixture_times()
    con = sqlite3.connect(str(db_path), timeout=30)
    con.execute("PRAGMA busy_timeout=30000")
    try:
        con.execute("DELETE FROM index_lines")
        con.execute("DELETE FROM power_cuts")
        con.execute("DELETE FROM segments")
        con.execute("DELETE FROM media_cards")
        con.execute("DELETE FROM cameras")
        try:
            con.execute("DELETE FROM sqlite_sequence")
        except sqlite3.OperationalError:
            pass

        def camera(cid, name, mount):
            con.execute("INSERT INTO cameras(id,name,mount,rec_state) VALUES (?,?,?,'停录')",
                        (cid, name, mount))

        def card(cid, label, slots):
            con.execute("INSERT INTO media_cards(camera_id,label,slot_count) VALUES (?,?,?)",
                        (cid, label, slots))

        def seg(cid, slot, seq, sealed_at, frames=4):
            opened = (parse_ts(sealed_at) - timedelta(minutes=4)).strftime("%Y-%m-%dT%H:%M:%SZ")
            cur = con.execute(
                """INSERT INTO segments(camera_id,slot_no,seq,state,frames,index_state,opened_at,sealed_at)
                   VALUES (?,?,?,'已封口',?,'已提交',?,?)""",
                (cid, slot, seq, frames, opened, sealed_at),
            )
            sid = cur.lastrowid
            con.execute("INSERT INTO index_lines(segment_id,state,at) VALUES (?, '已提交', ?)",
                        (sid, sealed_at))
            return sid

        camera(1, "前挡", "前风挡")
        camera(2, "后挡", "后风挡")
        card(2, "后卡", 4)
        if scenario == "twist35":
            card(1, "前卡", 2)
            seg(1, 0, SEQ_LATE, t["seq3_late"])    # 槽0：序号3，封得晚
            seg(1, 1, SEQ_EARLY, t["seq5_early"])  # 槽1：序号5，封得早
            seg(2, 0, 1, t["rear_early"])          # 后挡更早的一段
        elif scenario == "tie35":
            card(1, "前卡", 2)
            seg(1, 0, SEQ_LATE, t["tie"])
            seg(1, 1, SEQ_EARLY, t["tie"])         # 两段封口同一时刻
            seg(2, 0, 1, t["rear_early"])
        elif scenario == "single3":
            card(1, "前卡", 1)
            seg(1, 0, SEQ_LATE, t["seq3_late"])    # 前挡只有序号3
            seg(2, 0, 1, t["rear_early"])          # 后挡仍有更早的段
        elif scenario == "baseline":
            card(1, "前卡", 6)
            seg(1, 0, 1, "2026-12-01T01:04:00Z")
            seg(1, 1, 2, "2026-12-01T01:08:00Z")
        else:
            raise ValueError(f"未知场景 {scenario}")
        con.commit()
    finally:
        con.close()


def stage(server: Server, scenario: str, rep: Report):
    status, data = http_call("POST", server.base, "/api/夹具/布置", {"scenario": scenario})
    if status == 404:
        if server.external or server.db_path is None:
            raise RuntimeError("外部栈没有 /api/夹具/布置 接口，且未提供本地库路径，无法摆夹具")
        sqlite_stage(server.db_path, scenario)
        rep.check(f"夹具 {scenario} 已直接写入数据库", True, "（后端无夹具接口，走 sqlite 兜底）")
        return "sqlite"
    if status != 200:
        raise RuntimeError(f"布置夹具 {scenario} 失败 HTTP {status}: {data}")
    rep.check(f"夹具 {scenario} 已通过页面同款接口布置", True)
    return "http"


# --------------------------------------------------------------------------- #
# API 小封装
# --------------------------------------------------------------------------- #
def get_segments(server: Server):
    st, data = http_call("GET", server.base, "/api/片段")
    assert st == 200, f"GET /api/片段 -> {st} {data}"
    return data


def get_index(server: Server):
    st, data = http_call("GET", server.base, "/api/索引")
    assert st == 200, f"GET /api/索引 -> {st} {data}"
    return data


def get_face(server: Server, camera_id: int):
    st, data = http_call("GET", server.base, f"/api/环面?camera_id={camera_id}")
    assert st == 200, f"GET /api/环面 -> {st} {data}"
    return data


def get_rules(server: Server):
    st, data = http_call("GET", server.base, "/api/环规")
    assert st == 200, f"GET /api/环规 -> {st} {data}"
    return data


def set_mode(server: Server, mode: str):
    rules = get_rules(server)
    st, data = http_call("POST", server.base, "/api/环规", {
        "frames_per_seg": int(rules.get("frames_per_seg", 4)),
        "full_policy": rules.get("full_policy", "覆盖最旧"),
        "oldest_by": mode,
    })
    if st != 200:
        raise RuntimeError(f"设置比较方式 {mode} 失败 HTTP {st}: {data}")
    now = get_rules(server)
    return now.get("oldest_by")


def start_rec(server: Server, camera_id: int = 1):
    st, data = http_call("POST", server.base, f"/api/机位/{camera_id}/开录", {})
    assert st == 200, f"开录 -> {st} {data}"
    return data


def push_frame(server: Server, camera_id: int = 1, fault: str | None = None):
    headers = {"X-Reelring-Fault": fault} if fault else None
    return http_call("POST", server.base, "/api/采集/送帧",
                     {"camera_id": camera_id}, headers=headers)


def camera_rec_state(server: Server, camera_id: int):
    face = get_face(server, camera_id)
    return face["camera"]["rec_state"]


# --------------------------------------------------------------------------- #
# 独立 Oracle：只认片段册里读到的列，不看实现怎么写
# --------------------------------------------------------------------------- #
def oracle_pick(segments: list[dict], camera_id: int, mode: str):
    sealed = [s for s in segments
              if int(s["camera_id"]) == camera_id and s["state"] == "已封口"]
    if not sealed:
        return None, sealed
    if mode == MODE_SEQ:
        return min(sealed, key=lambda s: (int(s["seq"]), int(s["id"]))), sealed
    if mode == MODE_TIME:
        dated = [(parse_ts(s.get("sealed_at")), s) for s in sealed]
        if any(ts is None for ts, _ in dated):
            return "NO_TIME", sealed
        earliest = min(ts for ts, _ in dated)
        winners = [s for ts, s in dated if ts == earliest]
        if len(winners) > 1:
            return "TIE", winners
        return winners[0], sealed
    raise ValueError(mode)


def find_row(rows: list[dict], **kw):
    for row in rows:
        if all(row.get(k) == v for k, v in kw.items()):
            return row
    return None


# --------------------------------------------------------------------------- #
# 各断言场景
# --------------------------------------------------------------------------- #
def assert_rear_intact(rep: Report, server: Server, before: list[dict], tag: str):
    after = get_segments(server)
    rear_before = [s for s in before if int(s["camera_id"]) == 2]
    rear_after = [s for s in after if int(s["camera_id"]) == 2]
    rep.check(f"[{tag}] 后挡片段数量不变（{len(rear_before)}→{len(rear_after)}）",
              len(rear_before) == len(rear_after) == 1)
    for b in rear_before:
        a = find_row(rear_after, id=b["id"])
        rep.check(
            f"[{tag}] 后挡更早段 id={b['id']} seq={b['seq']} 未被前挡盖掉",
            a is not None and a["state"] == "已封口" and a["index_state"] == "已提交"
            and a["sealed_at"] == b["sealed_at"] and int(a["slot_no"]) == int(b["slot_no"]),
            f"before={b} after={a}",
        )
    face2 = get_face(server, 2)
    slot0 = next((sl for sl in face2["slots"] if sl["slot_no"] == 0), None)
    rb = rear_before[0]
    rep.check(f"[{tag}] 环面切到后挡，槽0 仍是 seq={rb['seq']} 已封口",
              slot0 is not None and slot0["seq"] == rb["seq"] and slot0["state"] == "已封口",
              f"slot0={slot0}")
    idx = get_index(server)
    rep.check(f"[{tag}] 后挡索引行仍已提交、无作废",
              any(i["segment_id"] == rb["id"] and i["state"] == "已提交" for i in idx)
              and not any(i["segment_id"] == rb["id"] and i["state"] == "作废" for i in idx))


def run_crosscheck_mode(rep: Report, server: Server, mode: str, expected_first_seq: int):
    """断言一的一个比较分支：拧序夹具 → 送一帧触发覆盖 → 全套对拍 → 送满 → 第二次覆盖。

    返回这一趟第一次实际盖掉的序号（供主流程做两种比较的拧花对拍）。
    """
    tag = f"对拍·{mode}"
    stage(server, "twist35", rep)
    echoed = set_mode(server, mode)
    rep.check(f"[{tag}] 环规已切到「{mode}」并持久化（回读 oldest_by={echoed!r}）",
              echoed == mode,
              "旧版后端可能不识别 oldest_by；若随后对拍失败即说明比较没生效")
    start_rec(server, 1)

    before = get_segments(server)
    front_sealed = [s for s in before if int(s["camera_id"]) == 1 and s["state"] == "已封口"]
    rep.check(f"[{tag}] 夹具确实拧序：前挡两段序号为 {{3,5}} 且封口时间 5 早于 3",
              {int(s["seq"]) for s in front_sealed} == {SEQ_LATE, SEQ_EARLY}
              and parse_ts(find_row(front_sealed, seq=SEQ_EARLY)["sealed_at"])
              < parse_ts(find_row(front_sealed, seq=SEQ_LATE)["sealed_at"]),
              f"front={[(s['seq'], s['sealed_at']) for s in front_sealed]}")
    for s in front_sealed:
        rep.check(f"[{tag}] 片段册可读 seq={s['seq']} 的封口时间列",
                  bool(s.get("sealed_at")), f"sealed_at={s.get('sealed_at')!r}")

    oracle, _ = oracle_pick(before, 1, mode)
    rep.check(f"[{tag}] 独立 Oracle 按{mode}算出应盖 seq={expected_first_seq}",
              isinstance(oracle, dict) and int(oracle["seq"]) == expected_first_seq,
              f"oracle={oracle}")

    status, pushed = push_frame(server, 1)
    rep.check(f"[{tag}] 满卡送帧触发覆盖成功 HTTP 200（实际 {status}）",
              status == 200 and isinstance(pushed, dict) and pushed.get("id") is not None,
              f"status={status} body={pushed}")
    if status != 200:
        return None

    after = get_segments(server)
    index_rows = get_index(server)
    face1 = get_face(server, 1)

    covered = [s for s in after if int(s["camera_id"]) == 1 and s["state"] == "已覆盖"]
    rep.check(f"[{tag}] 恰有一段前挡旧段被置为已覆盖（{len(covered)} 段）", len(covered) == 1,
              f"covered={[(s['id'], s['seq']) for s in covered]}")
    actual_victim = covered[0] if covered else None
    actual_seq = int(actual_victim["seq"]) if actual_victim else None
    rep.check(
        f"[{tag}] ★被盖序号对拍：实际盖 seq={actual_seq}，{mode} 应盖 seq={expected_first_seq}",
        actual_seq == expected_first_seq
        and isinstance(oracle, dict) and int(oracle["seq"]) == actual_seq,
        f"oracle_seq={oracle.get('seq') if isinstance(oracle, dict) else oracle} "
        f"actual={actual_seq}",
    )

    if actual_victim:
        void_rows = [i for i in index_rows
                     if i["segment_id"] == actual_victim["id"] and i["state"] == "作废"]
        rep.check(f"[{tag}] 索引作废行指向被盖段 id={actual_victim['id']} seq={actual_seq}",
                  len(void_rows) >= 1 and any(int(i.get("seq") or -1) == actual_seq for i in void_rows),
                  f"void={void_rows}")
        slot = next((sl for sl in face1["slots"] if sl["slot_no"] == actual_victim["slot_no"]), None)
        rep.check(
            f"[{tag}] 圆盘槽 {actual_victim['slot_no']} 改画新来的段 "
            f"seq={pushed.get('seq')}（id={pushed.get('id')}）",
            slot is not None and slot["segment_id"] == pushed["id"]
            and int(slot["seq"]) == int(pushed["seq"])
            and slot["state"] in ("写入中", "已封口"),
            f"slot={slot} pushed_seq={pushed.get('seq')}",
        )

    survivor_seq = SEQ_EARLY if actual_seq == SEQ_LATE else SEQ_LATE
    survivor = find_row(after, camera_id=1, seq=survivor_seq)
    rep.check(f"[{tag}] 没被盖的 seq={survivor_seq} 仍是已封口",
              survivor is not None and survivor["state"] == "已封口"
              and survivor["index_state"] == "已提交",
              f"survivor={survivor}")
    if survivor:
        rep.check(f"[{tag}] 幸存段 seq={survivor_seq} 的索引仍已提交",
                  any(i["segment_id"] == survivor["id"] and i["state"] == "已提交"
                      for i in index_rows))

    assert_rear_intact(rep, server, before, tag)

    # ---- 把新段送满（frames_per_seg 帧），再连续盖第二次，比较方式不变 ---- #
    rules = get_rules(server)
    fpp = int(rules.get("frames_per_seg", 4))
    for _ in range(fpp - 1):
        st, _ = push_frame(server, 1)
        if st != 200:
            rep.check(f"[{tag}] 送满新段过程中推送成功", False, f"HTTP {st}")
            break
    sealed_new = find_row(get_segments(server), id=pushed["id"])
    rep.check(f"[{tag}] 新来的段 seq={pushed['seq']} 已送满封口、索引已提交",
              sealed_new is not None and sealed_new["state"] == "已封口"
              and sealed_new["index_state"] == "已提交",
              f"new={sealed_new}")
    face1b = get_face(server, 1)
    slot_new = next((sl for sl in face1b["slots"] if sl["segment_id"] == pushed["id"]), None)
    rep.check(f"[{tag}] 圆盘该槽现在画的是已封口的新段 seq={pushed['seq']}",
              slot_new is not None and slot_new["state"] == "已封口"
              and int(slot_new["seq"]) == int(pushed["seq"]),
              f"slot={slot_new}")

    before2 = get_segments(server)
    oracle2, _ = oracle_pick(before2, 1, mode)
    st2, pushed2 = push_frame(server, 1)
    rep.check(f"[{tag}] 连续第二次覆盖触发成功 HTTP 200（实际 {st2}）", st2 == 200,
              f"status={st2} body={pushed2}")
    if st2 == 200 and isinstance(oracle2, dict):
        after2 = get_segments(server)
        victim2 = find_row(after2, id=oracle2["id"])
        second_seq = int(oracle2["seq"])
        rep.check(
            f"[{tag}] 第二次仍按同一种「{mode}」挑下一段：应盖 seq={second_seq}，"
            f"该段现已作废/已覆盖",
            victim2 is not None and victim2["state"] == "已覆盖"
            and victim2["index_state"] == "作废"
            and second_seq in (SEQ_LATE, SEQ_EARLY) and second_seq != expected_first_seq,
            f"oracle2={oracle2['id']} seq={second_seq} state={victim2 and victim2['state']}",
        )
        idx2 = get_index(server)
        rep.check(f"[{tag}] 第二次被盖段 seq={second_seq} 的索引行已作废",
                  any(i["segment_id"] == oracle2["id"] and i["state"] == "作废" for i in idx2))
        assert_rear_intact(rep, server, before, f"{tag}-第二次后")

    return actual_seq


def run_tie_reject(rep: Report, server: Server):
    """断言三：时间比较下封口时刻相同 -> 拒盖，不猜。"""
    tag = "同时刻拒盖"
    stage(server, "tie35", rep)
    echoed = set_mode(server, MODE_TIME)
    rep.check(f"[{tag}] 已切到按封口时间（回读 {echoed!r}）", echoed == MODE_TIME)
    start_rec(server, 1)
    before = get_segments(server)
    oracle, winners = oracle_pick(before, 1, MODE_TIME)
    rep.check(f"[{tag}] Oracle 判定为同时刻并列（{[s['seq'] for s in winners]}）",
              oracle == "TIE" and {int(s["seq"]) for s in winners} == {3, 5},
              f"oracle={oracle} winners={[s['seq'] for s in winners]}")

    state_before = [(s["id"], s["state"], s["index_state"], s["sealed_at"])
                    for s in before if int(s["camera_id"]) == 1]
    st, body = push_frame(server, 1)
    detail = ""
    if isinstance(body, dict):
        detail = str(body.get("detail") or body)
    rep.check(f"[{tag}] 同时刻送帧被拒绝（HTTP 409，实际 {st}）", st == 409,
              f"status={st} body={body}")
    rep.check(f"[{tag}] 拒绝理由明说分不出先后、本次不盖、不猜段",
              ("不盖" in detail and ("同" in detail or "先后" in detail or "时间" in detail)),
              f"detail={detail!r}")

    after = get_segments(server)
    state_after = [(s["id"], s["state"], s["index_state"], s["sealed_at"])
                   for s in after if int(s["camera_id"]) == 1]
    rep.check(f"[{tag}] 拒盖后前挡两段状态完全不变（都还是已封口/已提交、时间未动）",
              sorted(state_before) == sorted(state_after)
              and all(s["state"] == "已封口" and s["index_state"] == "已提交"
                      for s in after if int(s["camera_id"]) == 1),
              f"before={state_before}\nafter ={state_after}")
    idx = get_index(server)
    rep.check(f"[{tag}] 两条索引都仍是已提交，没有作废行",
               sum(1 for i in idx if i["camera_name"] == "前挡" and i["state"] == "作废") == 0
               and sum(1 for i in idx if i["camera_name"] == "前挡" and i["state"] == "已提交") >= 2)
    rep.check(f"[{tag}] 机位没有被连带停录（仍为录制中）",
              camera_rec_state(server, 1) == "录制中",
              f"rec={camera_rec_state(server, 1)}")
    face = get_face(server, 1)
    seqs_on_disk = {sl["slot_no"]: (sl["seq"], sl["state"]) for sl in face["slots"]
                    if sl["slot_no"] in (0, 1)}
    rep.check(f"[{tag}] 圆盘两槽仍画 seq3/seq5 且都已封口",
              seqs_on_disk.get(0) == (3, "已封口") and seqs_on_disk.get(1) == (5, "已封口"),
              f"disk={seqs_on_disk}")
    assert_rear_intact(rep, server, before, tag)

    # 对照：同一副同时刻夹具切回「听序号」，序号唯一 -> 应当正常盖掉序号 3，
    # 证明拒盖是时间比较的并列规则，而不是系统坏了。
    set_mode(server, MODE_SEQ)
    st2, body2 = push_frame(server, 1)
    after2 = get_segments(server)
    covered = [s for s in after2 if int(s["camera_id"]) == 1 and s["state"] == "已覆盖"]
    rep.check(f"[{tag}] 对照：切回听序号后同时刻夹具可正常盖掉 seq3（HTTP {st2}）",
              st2 == 200 and len(covered) == 1 and int(covered[0]["seq"]) == SEQ_LATE,
              f"status={st2} body={body2} covered={[(s['id'], s['seq']) for s in covered]}")


def run_single_front_only(rep: Report, server: Server):
    """断言二的补集：前挡只有序号 3 一段，绝不拿后挡更早的段来凑。"""
    tag = "后挡更早保全·仅序号3"
    stage(server, "single3", rep)
    set_mode(server, MODE_TIME)  # 时间模式下后挡那段比前挡 3 更早，最容易被错选
    start_rec(server, 1)
    before = get_segments(server)
    oracle, _ = oracle_pick(before, 1, MODE_TIME)
    rep.check(f"[{tag}] 前挡候选只有 seq3，Oracle 选它（不会跨机位选后挡 seq1）",
              isinstance(oracle, dict) and int(oracle["seq"]) == 3
              and int(oracle["camera_id"]) == 1, f"oracle={oracle}")
    st, body = push_frame(server, 1)
    after = get_segments(server)
    covered = [s for s in after if int(s["camera_id"]) == 1 and s["state"] == "已覆盖"]
    rep.check(f"[{tag}] 前挡盖掉的是自己的 seq3（HTTP {st}）",
              st == 200 and len(covered) == 1 and int(covered[0]["seq"]) == 3,
              f"status={st} body={body} covered={[(c['camera_id'], c['seq']) for c in covered]}")
    assert_rear_intact(rep, server, before, tag)


def run_crash_rollback(rep: Report, server: Server, mode: str):
    """断言四：盖中掐断 -> 回退；3/5 都还是已封口、索引都已提交；重试可盖对。"""
    tag = f"盖中失败回退·{mode}"
    stage(server, "twist35", rep)
    expected = SEQ_LATE if mode == MODE_SEQ else SEQ_EARLY
    set_mode(server, mode)
    start_rec(server, 1)
    before = get_segments(server)

    st, body = push_frame(server, 1, fault=FAULT_CUT)
    detail = str(body.get("detail") or body) if isinstance(body, dict) else str(body)
    rep.check(f"[{tag}] 掐断点请求以 5xx 失败 surfaced（实际 HTTP {st}）",
              st >= 500 and ("回退" in detail or "掐断" in detail or "故障" in detail),
              f"status={st} body={body}")

    after = get_segments(server)
    front = [s for s in after if int(s["camera_id"]) == 1]
    by_seq = {int(s["seq"]): s for s in front}
    rep.check(f"[{tag}] 回退后 seq3 与 seq5 都还是已封口",
              by_seq.get(3) and by_seq[3]["state"] == "已封口"
              and by_seq.get(5) and by_seq[5]["state"] == "已封口",
              f"front={[(s['seq'], s['state'], s['index_state']) for s in front]}")
    rep.check(f"[{tag}] 两段索引状态都还是已提交（没有任何作废/已覆盖落库）",
              all(s["index_state"] == "已提交" for s in (by_seq.get(3), by_seq.get(5)))
              and not any(s["state"] == "已覆盖" for s in front)
              and max(int(s["seq"]) for s in front) == 5,
              f"front={[(s['seq'], s['state'], s['index_state']) for s in front]}")
    idx = get_index(server)
    rep.check(f"[{tag}] 索引表中 3/5 的行都仍已提交、无作废行",
              all(any(i["segment_id"] == s["id"] and i["state"] == "已提交" for i in idx)
                  for s in (by_seq.get(3), by_seq.get(5)))
              and not any(i["state"] == "作废" for i in idx
                         if i.get("camera_name") == "前挡"))
    rep.check(f"[{tag}] 机位仍录制中、圆盘两槽原样（槽0=3 槽1=5 已封口）",
              camera_rec_state(server, 1) == "录制中",
              f"rec={camera_rec_state(server, 1)}")
    face = get_face(server, 1)
    disk = {sl["slot_no"]: (sl["seq"], sl["state"]) for sl in face["slots"]}
    rep.check(f"[{tag}] 圆盘未留下半截新段",
              disk.get(0) == (3, "已封口") and disk.get(1) == (5, "已封口"), f"disk={disk}")
    assert_rear_intact(rep, server, before, tag)

    # 不带故障重送：事务回退不留伤，正常盖到所听比较指定的那一段
    st2, body2 = push_frame(server, 1)
    after2 = get_segments(server)
    covered = [s for s in after2 if int(s["camera_id"]) == 1 and s["state"] == "已覆盖"]
    rep.check(f"[{tag}] 回退后重试成功并盖对 seq={expected}（HTTP {st2}）",
              st2 == 200 and len(covered) == 1 and int(covered[0]["seq"]) == expected,
              f"status={st2} body={body2} covered={[(s['seq']) for s in covered]}")


def run_restart_persistence(rep: Report, server: Server):
    """附加：关掉后端再开，谁被盖、谁还封着、比较设置都一致；重启后仍沿同一比较再盖一次。"""
    tag = "冷启动重启一致"
    if server.external or server.db_path is None:
        rep.skip(tag, "--base-url 外部栈无法由脚本重启进程")
        return
    stage(server, "twist35", rep)
    set_mode(server, MODE_SEQ)  # 用「听序号」走重启
    start_rec(server, 1)
    st, pushed = push_frame(server, 1)  # 盖掉 seq3，新段 seq6 落槽0
    assert st == 200, (st, pushed)
    rules = get_rules(server)
    for _ in range(int(rules["frames_per_seg"]) - 1):
        push_frame(server, 1)
    pre = {
        "segments": get_segments(server),
        "index": get_index(server),
        "face1": get_face(server, 1),
        "face2": get_face(server, 2),
        "rules": get_rules(server),
        "rec1": camera_rec_state(server, 1),
    }
    rep.check(f"[{tag}] 停掉前基线：seq3 已覆盖/作废，seq5 已封口，新段 seq={pushed['seq']} 已封口",
              any(s["seq"] == 3 and s["state"] == "已覆盖" and s["index_state"] == "作废"
                  for s in pre["segments"] if s["camera_id"] == 1)
              and any(s["seq"] == 5 and s["state"] == "已封口" for s in pre["segments"] if s["camera_id"] == 1)
              and any(s["id"] == pushed["id"] and s["state"] == "已封口" for s in pre["segments"]),
              "")

    server.restart()

    post_segments = get_segments(server)
    post_rules = get_rules(server)
    post_face1 = get_face(server, 1)
    post_face2 = get_face(server, 2)
    rep.check(f"[{tag}] 重启后比较方式仍是「序号」（{post_rules.get('oldest_by')!r}）",
              post_rules.get("oldest_by") == MODE_SEQ)
    rep.check(f"[{tag}] 重启后谁被盖、谁还封着与停掉前一致",
              sorted((s["id"], s["state"], s["index_state"]) for s in post_segments)
              == sorted((s["id"], s["state"], s["index_state"]) for s in pre["segments"]),
              "片段状态集合发生变化")
    rep.check(f"[{tag}] 重启后圆盘前挡槽位与停掉前一致",
              [(sl["slot_no"], sl["seq"], sl["state"], sl["index_state"]) for sl in post_face1["slots"]]
              == [(sl["slot_no"], sl["seq"], sl["state"], sl["index_state"]) for sl in pre["face1"]["slots"]])
    rep.check(f"[{tag}] 重启后后挡圆盘与片段原样",
              [(sl["slot_no"], sl["seq"], sl["state"]) for sl in post_face2["slots"]]
              == [(sl["slot_no"], sl["seq"], sl["state"]) for sl in pre["face2"]["slots"]])
    # 重启后再连续盖一次：仍听序号 -> 剩下的旧段是 seq5
    st, body = push_frame(server, 1)
    after = get_segments(server)
    covered5 = [s for s in after if int(s["camera_id"]) == 1 and s["seq"] == 5 and s["state"] == "已覆盖"]
    rep.check(f"[{tag}] 重启后沿同一种「序号」比较第二次盖掉剩余旧段 seq5（HTTP {st}）",
              st == 200 and len(covered5) == 1, f"status={st} body={body}")


def run_source_guard(rep: Report):
    """静态防皮：覆盖选择必须是按列 ORDER BY，不许按文件名/目录排序，也不许只改片段册排序皮。"""
    svc = BACKEND_DIR / "app" / "services" / "ring.py"
    if not svc.exists():
        rep.skip("排序依据静态检查", f"找不到 {svc}")
        return
    src = svc.read_text(encoding="utf-8")
    rep.check("覆盖选择保留按序号列排序（ORDER BY seq）",
              "ORDER BY seq ASC" in src.replace("\n", " "))
    rep.check("覆盖选择具备按封口时间列排序（ORDER BY sealed_at）",
              "ORDER BY sealed_at ASC" in src.replace("\n", " "))
    banned = ["listdir", "os.listdir", "glob.glob", "sorted(os", "Path(\".\""]
    hit = [b for b in banned if b in src]
    rep.check("覆盖路径没有按文件名/目录列举排序", not hit, f"命中 {hit}")
    seg_router = BACKEND_DIR / "app" / "routers" / "ring.py"
    seg_src = seg_router.read_text(encoding="utf-8") if seg_router.exists() else ""
    rep.check("片段册接口 /api/片段 用 SELECT s.* 带出 sealed_at 封口时间列",
              "FROM segments s" in seg_src and "ORDER BY s.id DESC" in seg_src
              and "sealed_at" in src)
    rules_router = BACKEND_DIR / "app" / "routers" / "card.py"
    rules_src = rules_router.read_text(encoding="utf-8") if rules_router.exists() else ""
    rep.check("环规接口持久化 oldest_by 比较选择",
              "oldest_by" in rules_src and "normalize_oldest_by" in rules_src)


# --------------------------------------------------------------------------- #
# 主流程
# --------------------------------------------------------------------------- #
def ensure_server_interpreter(args):
    """自拉后端需要 uvicorn：当前解释器没装时，复用备好的 venv 重跑本脚本。

    对接外部 --base-url 时脚本只用标准库，不需要 uvicorn。
    """
    if args.base_url:
        return
    try:
        import uvicorn  # noqa: F401
        return
    except ImportError:
        pass
    candidates = []
    env_venv = os.environ.get("REELRING_VENV")
    if env_venv:
        candidates.append(Path(env_venv) / "bin" / "python")
    candidates.append(Path("/tmp/reelring-venv") / "bin" / "python")
    for cand in candidates:
        if cand.exists() and os.access(cand, os.X_OK):
            print(f"[bootstrap] {sys.executable} 缺少 uvicorn，改用 {cand} 重跑本脚本")
            os.execv(str(cand), [str(cand), str(Path(__file__).resolve()), *sys.argv[1:]])
    print("当前解释器缺少 fastapi/uvicorn，也找不到 /tmp/reelring-venv。")
    print("请改运行：bash scripts/run_compare.sh（会自动建 venv 并安装 backend/requirements.txt）")
    raise SystemExit(2)


def main() -> int:
    ap = argparse.ArgumentParser(description="环录匣最旧覆盖比较脚本（四条断言）")
    ap.add_argument("--base-url", help="对已运行的栈测试，例如 http://127.0.0.1:12600；不指定则自拉后端+临时库")
    ap.add_argument("--db", help="自拉后端时使用的 SQLite 路径（默认临时目录）")
    ap.add_argument("--port", type=int, help="自拉后端端口（默认自动选空闲端口）")
    args = ap.parse_args()

    ensure_server_interpreter(args)

    rep = Report()
    tmpdir = None
    if args.base_url:
        server = Server(args.base_url.rstrip("/"), None, None)
        print(f"[模式] 对接外部栈 {server.base}")
    else:
        tmpdir = Path(tempfile.mkdtemp(prefix="reelring-cmp-"))
        db_path = Path(args.db) if args.db else tmpdir / "reelring.db"
        port = args.port or Server.free_port()
        server = Server(None, db_path, port)
        print(f"[模式] 自拉后端 cwd={BACKEND_DIR} python={sys.executable}")
        print(f"[库] {db_path}（日志 {db_path.parent / 'uvicorn.log'}）")

    try:
        server.start()
        print(f"[就绪] {server.base} /api/健康 正常")

        rep.section("断言一 · 被盖序号对拍（同一拧序夹具，两种比较各跑一趟）")
        observed = {}
        observed[MODE_SEQ] = run_crosscheck_mode(rep, server, MODE_SEQ, expected_first_seq=SEQ_LATE)
        observed[MODE_TIME] = run_crosscheck_mode(rep, server, MODE_TIME, expected_first_seq=SEQ_EARLY)
        # 拧花性质是硬断言：同一副 3/5 夹具，两种比较实际盖掉的序号必须不同，
        # 且各自等于所听比较的期望（3 vs 5）。若实现把两种比较做成同一条排序，
        # 这里和上面的 ★对拍 会同时失败——正是“先盖错段时对拍必须失败”的闸门。
        rep.check(
            "拧花对拍：听序号实际盖 3、听时间实际盖 5，同一夹具被盖序号不同",
            observed[MODE_SEQ] == SEQ_LATE and observed[MODE_TIME] == SEQ_EARLY
            and observed[MODE_SEQ] != observed[MODE_TIME],
            f"observed={observed}",
        )

        rep.section("断言二 · 后挡更早保全（含前挡只剩序号 3 的情形）")
        run_single_front_only(rep, server)

        rep.section("断言三 · 同时刻拒盖（两边都不许猜）")
        run_tie_reject(rep, server)

        rep.section("断言四 · 盖中失败回退（被盖已作废、新段未落上的掐断点）")
        run_crash_rollback(rep, server, MODE_SEQ)
        run_crash_rollback(rep, server, MODE_TIME)

        rep.section("附加 · 后端关掉再开（冷启动）状态一致")
        run_restart_persistence(rep, server)

        rep.section("附加 · 排序依据与片段册封口时间列（防只改排序皮）")
        run_source_guard(rep)
    except Exception as exc:  #  setup 级失败也要如实报出
        print(f"\n💥 脚本自身/环境异常：{type(exc).__name__}: {exc}")
        if not server.external:
            tail = server._log_tail()
            if tail:
                print("----- uvicorn 日志尾部 -----\n" + tail)
        rep.failed.append(("脚本运行", str(exc)))
    finally:
        server.stop()

    print("\n" + "#" * 72)
    print(f"通过 {rep.passed} 项；失败 {len(rep.failed)} 项；跳过 {len(rep.skipped)} 项")
    for name, detail in rep.failed:
        print(f"  FAIL · {name} :: {detail[:240]}")
    if tmpdir:
        print(f"临时现场保留在：{tmpdir}（可查看其中 reelring.db 与 uvicorn.log）")
    print("#" * 72)
    return 1 if rep.failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
