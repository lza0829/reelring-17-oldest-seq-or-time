import React, { useEffect, useState } from "react";
import { api } from "../api";

export default function Ingest() {
  const [cams, setCams] = useState([]);
  const [cid, setCid] = useState(1);
  const [last, setLast] = useState(null);
  const [err, setErr] = useState("");
  const [fault, setFault] = useState(false);

  useEffect(() => {
    api("/机位").then((rows) => {
      setCams(rows);
      if (rows[0]) setCid(rows[0].id);
    }).catch((e) => setErr(e.message));
  }, []);

  const push = async () => {
    setErr("");
    setLast(null);
    try {
      const opts = { method: "POST", body: JSON.stringify({ camera_id: cid }) };
      if (fault) opts.headers = { "X-Reelring-Fault": "cover_after_obsolete" };
      const seg = await api("/采集/送帧", opts);
      setLast(seg);
    } catch (e) {
      setErr(e.message);
    }
  };

  return (
    <section className="sheet">
      <h2>采集</h2>
      <div className="form-line">
        <select value={cid} onChange={(e) => setCid(Number(e.target.value))}>
          {cams.map((c) => (
            <option key={c.id} value={c.id}>{c.name} · {c.rec_state}</option>
          ))}
        </select>
        <button onClick={push}>送入一帧</button>
        <label className="check-line">
          <input type="checkbox" checked={fault} onChange={(e) => setFault(e.target.checked)} />
          盖中掐断（被盖段已作废、新段未落上时注入失败，验回退）
        </label>
      </div>
      <p className="hint">
        卡满时这一帧会触发覆盖：先按「环规」选定的唯一比较挑旧段，把旧段索引置废，
        再把新段落进同一槽。勾选掐断后，服务端在两步之间失败并整体回退——
        去「片段」「索引」页看，两段应仍是已封口、索引仍已提交；取消勾选重送即可正常盖。
      </p>
      {err && <p className="err">{err}</p>}
      {last && (
        <p>
          片段 {last.seq} 槽 {last.slot_no} · 已写 {last.frames} 帧 ·
          <span className={`tag tag-${last.state}`}>{last.state}</span>
          <span className={`tag tag-${last.index_state}`}>{last.index_state}</span>
        </p>
      )}
    </section>
  );
}
