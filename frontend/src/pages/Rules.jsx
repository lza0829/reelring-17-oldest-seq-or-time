import React, { useEffect, useState } from "react";
import { api } from "../api";

export default function Rules() {
  const [frames, setFrames] = useState(4);
  const [policy, setPolicy] = useState("覆盖最旧");
  const [oldestBy, setOldestBy] = useState("序号");
  const [err, setErr] = useState("");
  const [ok, setOk] = useState("");

  useEffect(() => {
    api("/环规").then((r) => {
      setFrames(r.frames_per_seg);
      setPolicy(r.full_policy);
      setOldestBy(r.oldest_by || "序号");
    }).catch((e) => setErr(e.message));
  }, []);

  const save = async () => {
    setErr("");
    setOk("");
    try {
      const r = await api("/环规", {
        method: "POST",
        body: JSON.stringify({
          frames_per_seg: Number(frames),
          full_policy: policy,
          oldest_by: oldestBy,
        }),
      });
      setOldestBy(r.oldest_by || oldestBy);
      setOk(`已记下：每段 ${r.frames_per_seg} 帧，卡满 ${r.full_policy}，最旧按「${r.oldest_by}」挑`);
    } catch (e) {
      setErr(e.message);
    }
  };

  return (
    <section className="sheet">
      <h2>环规</h2>
      <div className="form-line">
        <label>每段帧数 <input type="number" min="2" max="30" value={frames} onChange={(e) => setFrames(e.target.value)} /></label>
        <label>
          卡满
          <select value={policy} onChange={(e) => setPolicy(e.target.value)}>
            <option value="覆盖最旧">覆盖最旧</option>
            <option value="停录">停录</option>
          </select>
        </label>
        <label>
          最旧只听一种比较
          <select value={oldestBy} onChange={(e) => setOldestBy(e.target.value)}>
            <option value="序号">听序号：序号最小先盖（哪怕封得更晚）</option>
            <option value="封口时间">听封口时间：封得最早先盖（哪怕序号更大）</option>
          </select>
        </label>
        <button onClick={save}>保存</button>
      </div>
      <p className="hint">
        序号和封口时间可能是拧着的（序号大的反而封得早）。这里选哪一种，卡满覆盖就只按哪一种挑；
        连续盖两次、后端重启后都沿用同一种。选「封口时间」时若两段封口同一时刻、分不出先后，
        这一帧不盖，两边都不猜。比较只在本机这张环规上生效，前挡永远不会去盖后挡的段。
      </p>
      {err && <p className="err">{err}</p>}
      {ok && <p className="ok-line">{ok}</p>}
    </section>
  );
}
