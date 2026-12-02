import React, { useCallback, useEffect, useState } from "react";
import { Link } from "react-router-dom";
import { api } from "../api";

const SCENARIOS = [
  {
    key: "twist35",
    label: "摆拧序：序号3封得晚 / 序号5封得早",
    desc: "前挡卡 2 槽已满：槽0=序号3（封口更晚），槽1=序号5（封口更早）；后挡另有一段封得更早。",
  },
  {
    key: "tie35",
    label: "摆同时刻：3 与 5 封口时间相同",
    desc: "两段封口时间改成同一时刻，用来验证按时间比较时这次不盖、两边都不猜。",
  },
  {
    key: "single3",
    label: "摆只有序号3一段（前卡1槽）",
    desc: "前挡只剩序号 3，后挡仍有更早的段；验证不拿后挡的段来凑。",
  },
  {
    key: "baseline",
    label: "回到初始种子（序号1/2，前卡6槽）",
    desc: "恢复仓库自带的初始夹具。",
  },
];

export default function Fixture() {
  const [rows, setRows] = useState([]);
  const [rules, setRules] = useState(null);
  const [msg, setMsg] = useState("");
  const [err, setErr] = useState("");
  const [busy, setBusy] = useState("");

  const load = useCallback(async () => {
    const [segs, rule] = await Promise.all([api("/片段"), api("/环规")]);
    setRows(segs);
    setRules(rule);
  }, []);

  useEffect(() => {
    load().catch((e) => setErr(e.message));
  }, [load]);

  const act = async (key, path, body, note) => {
    setErr("");
    setMsg("");
    setBusy(key);
    try {
      const r = await api(path, { method: "POST", body: JSON.stringify(body) });
      setMsg(note || `已布置：${r.scenario || r.ok}`);
      await load();
    } catch (e) {
      setErr(e.message);
    } finally {
      setBusy("");
    }
  };

  const stage = (s) => act(s.key, "/夹具/布置", { scenario: s.key }, `夹具「${s.label}」已摆好，请先到「片段」页看封口时间列`);
  const align = () => act("align", "/夹具/对齐封口时间", { camera_id: 1 }, "前挡所有已封口段的封口时间已对齐到同一时刻");

  const front = rows.filter((s) => s.camera_name === "前挡");
  const rear = rows.filter((s) => s.camera_name === "后挡");

  return (
    <section className="sheet">
      <h2>摆夹具</h2>
      <p className="hint">
        走查顺序：先在「片段」页读每段的<b>封口时间</b>列（不能只靠序号猜谁更早）→
        在「环规」页选定这一趟只听的一种比较 → 回本页摆夹具 → 到「采集」页开录并送帧送满 →
        回「索引」页核作废行 → 看「环面」圆盘该槽改画的新段 → 最后切到后挡旁读确认没被盖。
      </p>
      <div className="fixture-grid">
        {SCENARIOS.map((s) => (
          <div key={s.key} className="fixture-card">
            <button className="fixture-btn" disabled={!!busy} onClick={() => stage(s)}>
              {busy === s.key ? "布置中…" : s.label}
            </button>
            <p className="hint">{s.desc}</p>
          </div>
        ))}
        <div className="fixture-card">
          <button className="ghost" disabled={!!busy} onClick={align}>
            {busy === "align" ? "对齐中…" : "把前挡已封口段封口时间改成同一时刻"}
          </button>
          <p className="hint">摆好拧序后再点它，等价于“把两段封口时间改成同一时刻再送”。</p>
        </div>
      </div>

      {rules && (
        <p className="hint">
          当前环规：每段 {rules.frames_per_seg} 帧 · 卡满 {rules.full_policy} ·
          最旧比较 = <b>{rules.oldest_by || "序号"}</b>
          （要换比较去 <Link to="/rules">环规页</Link> 保存）
        </p>
      )}
      {msg && <p className="ok-line">{msg}</p>}
      {err && <p className="err">{err}</p>}

      <h3>前挡片段册（{front.length}）</h3>
      <table>
        <thead>
          <tr><th>序号</th><th>槽</th><th>帧</th><th>文件</th><th>索引</th><th>封口时间</th></tr>
        </thead>
        <tbody>
          {front.map((s) => (
            <tr key={s.id}>
              <td className="mono">{s.seq}</td>
              <td className="mono">{s.slot_no}</td>
              <td>{s.frames}</td>
              <td><span className={`tag tag-${s.state}`}>{s.state}</span></td>
              <td><span className={`tag tag-${s.index_state}`}>{s.index_state}</span></td>
              <td className="mono">{s.sealed_at || "—"}</td>
            </tr>
          ))}
          {front.length === 0 && <tr><td colSpan={6} className="hint">（暂无前挡片段）</td></tr>}
        </tbody>
      </table>

      <h3>后挡片段旁读（{rear.length}）</h3>
      <table>
        <thead>
          <tr><th>序号</th><th>槽</th><th>文件</th><th>索引</th><th>封口时间</th></tr>
        </thead>
        <tbody>
          {rear.map((s) => (
            <tr key={s.id}>
              <td className="mono">{s.seq}</td>
              <td className="mono">{s.slot_no}</td>
              <td><span className={`tag tag-${s.state}`}>{s.state}</span></td>
              <td><span className={`tag tag-${s.index_state}`}>{s.index_state}</span></td>
              <td className="mono">{s.sealed_at || "—"}</td>
            </tr>
          ))}
          {rear.length === 0 && <tr><td colSpan={5} className="hint">（后挡暂无片段）</td></tr>}
        </tbody>
      </table>
    </section>
  );
}
