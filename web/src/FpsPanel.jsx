import { Empty, Badge } from './ui.jsx';

function fmtFps(val) {
  if (val === null || val === undefined || Number.isNaN(Number(val))) return '—';
  return Number(val).toFixed(1);
}

function fmtMs(ms) {
  if (ms === null || ms === undefined || Number.isNaN(Number(ms))) return '—';
  const n = Number(ms);
  return n >= 1000 ? `${(n / 1000).toFixed(1)}s` : `${n}ms`;
}

function fmtFrameMs(us) {
  if (us === null || us === undefined || Number.isNaN(Number(us))) return '—';
  const ms = Number(us) / 1000;
  return `${ms >= 100 ? ms.toFixed(1) : ms.toFixed(2)}ms`;
}

function fpsTone(fpsVal, fault = false) {
  if (fault) return 'warn';
  if (fpsVal === null || fpsVal === undefined) return 'idle';
  if (fpsVal >= 60) return 'good';
  if (fpsVal >= 20) return 'info';
  return 'warn';
}

function LiveIntervalsChart({ intervals }) {
  const rows = (intervals || []).filter((iv) => iv.dt_s !== null && iv.dt_s !== undefined && iv.fps !== null);
  if (!rows.length) return null;
  const maxFps = Math.max(144, ...rows.map((r) => Number(r.fps) || 0));
  const W = 640;
  const H = 132;
  const padL = 34;
  const padR = 10;
  const padT = 12;
  const padB = 22;
  const plotW = W - padL - padR;
  const plotH = H - padT - padB;
  const step = plotW / rows.length;
  const barW = Math.max(6, Math.min(28, step * 0.7));

  const yFor = (v) => padT + plotH - (Math.min(maxFps, Math.max(0, v)) / maxFps) * plotH;

  return (
    <div className="fps-chart-wrap">
      <svg className="fps-chart" viewBox={`0 0 ${W} ${H}`} role="img" aria-label="NT01_GPU_LIVE interval FPS chart">
        {[0, 60, 120, 144].filter((v) => v <= maxFps).map((ref) => {
          const y = yFor(ref);
          return (
            <g key={ref}>
              <line x1={padL} y1={y} x2={W - padR} y2={y} className="fps-grid-line" />
              <text x={padL - 4} y={y + 3} textAnchor="end" className="fps-axis-text">{ref}</text>
            </g>
          );
        })}
        {rows.map((iv, idx) => {
          const val = Number(iv.fps) || 0;
          const x = padL + idx * step + (step - barW) / 2;
          const y = yFor(val);
          const h = Math.max(1.5, padT + plotH - y);
          const cls = iv.fsr_fault
            ? 'fps-bar is-fault'
            : val >= 60 ? 'fps-bar is-good' : val >= 20 ? 'fps-bar is-mid' : 'fps-bar is-low';
          return (
            <g key={iv.b}>
              <rect x={x} y={y} width={barW} height={h} rx={2} className={cls}>
                <title>{`b=${iv.b} (${iv.t_s}s): ${val.toFixed(1)} FPS · Δsw=${iv.d_sw_ret} · Δt=${iv.dt_s}s · fsr=${iv.fsr}`}</title>
              </rect>
              {rows.length <= 24 || idx % 2 === 0 ? (
                <text x={x + barW / 2} y={H - 5} textAnchor="middle" className="fps-axis-text">
                  {`b${iv.b}`}
                </text>
              ) : null}
            </g>
          );
        })}
      </svg>
    </div>
  );
}

export function FpsPanel({ fps, fpsPhases }) {
  const phases = Array.isArray(fpsPhases) && fpsPhases.length
    ? fpsPhases
    : (Array.isArray(fps?.phases) ? fps.phases : []);
  const intervals = Array.isArray(fps?.live_intervals) ? fps.live_intervals : [];
  const hasData = Boolean(fps?.has_data || phases.length || intervals.length);

  if (!hasData) {
    return <Empty icon="activity">暂无 FPS / 帧率采样数据（无 usb-kernel.log 或未产生 swap 采样）</Empty>;
  }

  const totalSwaps = fps?.sw_retire ?? fps?.total_swaps ?? 0;
  const subSwaps = fps?.sw_submit ?? 0;
  const cpuSwaps = fps?.sw_cpu ?? 0;
  const dropSwaps = fps?.drop_vs_submit ?? Math.max(0, subSwaps - totalSwaps);
  const peak = fps?.peak_phase_fps ?? fps?.peak_interval_fps;
  const faults = fps?.fsr_fault_beats ?? 0;
  const errs = (fps?.err_total ?? 0) + (fps?.to_total ?? 0);

  const minVals = phases.map((p) => p.min_us).filter((v) => v !== null && v !== undefined);
  const maxVals = phases.map((p) => p.max_us).filter((v) => v !== null && v !== undefined);
  const minFrameUs = fps?.min_frame_us ?? (minVals.length ? Math.min(...minVals) : null);
  const maxFrameUs = fps?.max_frame_us ?? (maxVals.length ? Math.max(...maxVals) : null);
  let avgFrameUs = fps?.avg_frame_us ?? null;
  if (avgFrameUs == null) {
    const avgRows = phases.filter((p) => p.avg_us !== null && p.avg_us !== undefined);
    if (avgRows.length) {
      const wSum = avgRows.reduce((acc, p) => acc + Number(p.avg_us) * (Number(p.n_frames ?? p.sw_ret ?? p.frames ?? 1) || 1), 0);
      const wTot = avgRows.reduce((acc, p) => acc + (Number(p.n_frames ?? p.sw_ret ?? p.frames ?? 1) || 1), 0);
      if (wTot > 0) avgFrameUs = Math.round(wSum / wTot);
    }
  }
  const dropActRows = phases.filter((p) => p.drop_act !== null && p.drop_act !== undefined);
  const dropTotRows = phases.filter((p) => p.drop_tot !== null && p.drop_tot !== undefined);
  const dropFrames = fps?.drop_frames ?? (dropActRows.length ? dropActRows.reduce((acc, p) => acc + Number(p.drop_act), 0) : null);
  const dropFramesTotal = fps?.drop_frames_total ?? (dropTotRows.length ? dropTotRows.reduce((acc, p) => acc + Number(p.drop_tot), 0) : null);
  const low1Vals = phases.map((p) => p.low1_fps).filter((v) => v !== null && v !== undefined);
  const low1Fps = fps?.low1_fps ?? (low1Vals.length ? Math.min(...low1Vals) : null);

  return (
    <div className="fps-panel">
      <div className="fps-kpi-grid">
        <div className="fps-kpi">
          <span className="fps-kpi-label">平均 Avg FPS</span>
          <span className="fps-kpi-value mono">{fmtFps(fps?.avg_fps ?? fps?.overall_fps)}</span>
          <span className="fps-kpi-sub">
            {fps?.bench_done?.total_ms ? `2m total ${fmtMs(fps.bench_done.total_ms)}` : (fps?.overall_fps != null ? `overall ${fmtFps(fps.overall_fps)}` : 'wall-clock')}
          </span>
        </div>
        <div className="fps-kpi">
          <span className="fps-kpi-label">活跃 Active FPS</span>
          <span className="fps-kpi-value mono">{fmtFps(fps?.active_fps)}</span>
          <span className="fps-kpi-sub">非空闲阶段/区间均值</span>
        </div>
        <div className="fps-kpi">
          <span className="fps-kpi-label">峰值 Peak FPS</span>
          <span className="fps-kpi-value mono">{fmtFps(peak)}</span>
          <span className="fps-kpi-sub">{fps?.peak_phase_fps != null ? 'phase peak' : 'live interval peak'}</span>
        </div>
        <div className="fps-kpi">
          <span className="fps-kpi-label">帧时间 (Min / Avg / Max)</span>
          <span className="fps-kpi-value mono">{fmtFrameMs(avgFrameUs)}</span>
          <span className="fps-kpi-sub">{`min ${fmtFrameMs(minFrameUs)} · max ${fmtFrameMs(maxFrameUs)}`}</span>
        </div>
        <div className="fps-kpi">
          <span className="fps-kpi-label">丢帧数目 (Drop)</span>
          <span className="fps-kpi-value">
            <Badge tone={dropFrames === 0 ? 'good' : (dropFrames > 0 ? 'warn' : 'idle')}>
              {dropFrames != null ? `${dropFrames}` : '—'}
            </Badge>
          </span>
          <span className="fps-kpi-sub">{`drop_tot=${dropFramesTotal ?? '—'} · 1%low=${fmtFps(low1Fps)}`}</span>
        </div>
        <div className="fps-kpi">
          <span className="fps-kpi-label">Swaps (Retire/Sub)</span>
          <span className="fps-kpi-value mono">{totalSwaps} / {subSwaps}</span>
          <span className="fps-kpi-sub">{`cpu=${cpuSwaps} · drop=${dropSwaps}`}</span>
        </div>
        <div className="fps-kpi">
          <span className="fps-kpi-label">VSync / SMMU</span>
          <span className="fps-kpi-value">
            <Badge tone={faults > 0 || errs > 0 ? 'warn' : 'good'}>
              {`fsr=${fps?.fsr_final || '—'} · fault=${faults}`}
            </Badge>
          </span>
          <span className="fps-kpi-sub">{`vsync=${fps?.vsync_total ?? 0} · err/to=${errs}`}</span>
        </div>
      </div>

      {phases.length > 0 ? (
        <div className="fps-section">
          <div className="fps-section-head">
            <b>分阶段 FPS（Per-Phase）</b>
            <span className="muted small">{phases.length} phases</span>
          </div>
          <div className="fps-table-wrap">
            <table className="fps-table">
              <thead>
                <tr>
                  <th>Phase</th>
                  <th>时长</th>
                  <th>Swaps (Sub / Ret)</th>
                  <th>FPS</th>
                  <th>Active</th>
                  <th>最小帧</th>
                  <th>平均帧</th>
                  <th>最大帧</th>
                  <th>丢帧 (活跃/总)</th>
                  <th>p50 / p95</th>
                  <th>VSync</th>
                  <th>FSR</th>
                </tr>
              </thead>
              <tbody>
                {phases.map((p, idx) => {
                  const fpsVal = p.fps;
                  const pct = fpsVal != null ? Math.min(100, Math.max(0, (Number(fpsVal) / 144) * 100)) : 0;
                  const swSub = p.sw_sub ?? '—';
                  const swRet = p.sw_ret ?? p.frames ?? '—';
                  return (
                    <tr key={`${p.phase}-${idx}`}>
                      <td className="mono"><b>{p.phase}</b></td>
                      <td className="mono">{fmtMs(p.dur_ms)}</td>
                      <td className="mono">{`${swSub} / ${swRet}`}</td>
                      <td>
                        <div className="fps-bar-cell">
                          <Badge tone={fpsTone(fpsVal, p.fsr_fault)} compact>{fmtFps(fpsVal)}</Badge>
                          <span className="fps-mini-track" aria-hidden="true">
                            <span className="fps-mini-fill" style={{ width: `${pct}%` }} />
                          </span>
                        </div>
                      </td>
                      <td className="mono">{p.afps != null ? fmtFps(p.afps) : (p.p50_hz != null ? `${fmtFps(p.p50_hz)}Hz` : '—')}</td>
                      <td className="mono">{fmtFrameMs(p.min_us)}</td>
                      <td className="mono">{fmtFrameMs(p.avg_us)}</td>
                      <td className="mono">{fmtFrameMs(p.max_us)}</td>
                      <td className="mono">
                        {p.drop_act != null ? (
                          <Badge tone={p.drop_act === 0 ? 'good' : 'warn'} compact>
                            {`${p.drop_act} / ${p.drop_tot ?? p.drop_act}`}
                          </Badge>
                        ) : '—'}
                      </td>
                      <td className="mono small muted">
                        {p.p50_us != null ? `${(p.p50_us / 1000).toFixed(1)} / ${p.p95_us != null ? (p.p95_us / 1000).toFixed(1) : '—'} ms` : '—'}
                      </td>
                      <td className="mono">{p.vsync ?? '—'}</td>
                      <td className="mono">
                        {p.fsr ? (
                          <span className={p.fsr_fault ? 'tone-text-warn' : 'muted'}>{p.fsr}</span>
                        ) : '—'}
                      </td>
                    </tr>
                  );
                })}
              </tbody>
            </table>
          </div>
        </div>
      ) : null}

      {intervals.length > 0 ? (
        <div className="fps-section">
          <div className="fps-section-head">
            <b>NT01_GPU_LIVE Swap 帧率时间线</b>
            <span className="muted small">{intervals.length} beats</span>
          </div>
          <LiveIntervalsChart intervals={intervals} />
          <details className="raw-block">
            <summary>查看 NT01_GPU_LIVE 区间明细（{intervals.length} beats）</summary>
            <div className="fps-table-wrap">
              <table className="fps-table compact">
                <thead>
                  <tr>
                    <th>b</th>
                    <th>t (s)</th>
                    <th>Δt</th>
                    <th>Δsw_ret</th>
                    <th>FPS</th>
                    <th>Δsw_sub</th>
                    <th>CPU</th>
                    <th>VSync</th>
                    <th>FSR</th>
                    <th>Err/To</th>
                  </tr>
                </thead>
                <tbody>
                  {intervals.map((iv) => (
                    <tr key={iv.b}>
                      <td className="mono">{iv.b}</td>
                      <td className="mono">{iv.t_s != null ? iv.t_s.toFixed(1) : '—'}</td>
                      <td className="mono">{iv.dt_s != null ? `${iv.dt_s.toFixed(1)}s` : '—'}</td>
                      <td className="mono">{iv.d_sw_ret}</td>
                      <td>
                        {iv.fps != null
                          ? <Badge tone={fpsTone(iv.fps, iv.fsr_fault)} compact>{fmtFps(iv.fps)}</Badge>
                          : <span className="muted">—</span>}
                      </td>
                      <td className="mono">{iv.d_sw_sub}</td>
                      <td className="mono">{iv.sw_cpu}</td>
                      <td className="mono">{iv.vsync}</td>
                      <td className={`mono ${iv.fsr_fault ? 'tone-text-warn' : 'muted'}`}>{iv.fsr}</td>
                      <td className="mono">{`${iv.err}/${iv.to}`}</td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          </details>
        </div>
      ) : null}
    </div>
  );
}
