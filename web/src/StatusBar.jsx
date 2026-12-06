import { eventText, fmtAgo, fmtDuration, fmtTime, stateMeta, stepMeta } from './format.js';
import { Badge, StateBadge } from './ui.jsx';

function Counter({ value, label, tone }) {
  const count = Number(value || 0);
  return (
    <span className={`stat-counter tone-${tone}${count ? '' : ' is-zero'}`} title={label}>
      <b>{count}</b>
      <span>{label}</span>
    </span>
  );
}

export function StatusBar({ view, loading, lastRefresh }) {
  if (!view) {
    return (
      <section className="statusbar is-placeholder">
        <span className="muted">{loading ? '正在加载设备状态…' : '未选择设备'}</span>
      </section>
    );
  }
  const snapshot = view.state_snapshot || {};
  const meta = stateMeta(snapshot.state || view.state);
  const battery = snapshot.battery;
  const active = view.active || {};
  const stats = view.queue?.stats || {};
  const lock = view.queue?.lock;
  const needsPhysical = Boolean(snapshot.needs_physical) || snapshot.state === 'needs_physical';
  const lastEvent = eventText(snapshot.last_event);
  const step = stepMeta(active.step, active.step_label);
  const isDumping = active.step === 'dumping';

  return (
    <section className={`statusbar tone-${meta.tone}`} aria-label="设备状态">
      <div className="status-lead">
        <StateBadge state={snapshot.state || view.state} big />
        <div className="status-id">
          <div className="status-title-line">
            <b>{view.device_id}</b>
            <span className="mono muted status-serial">{view.serial || 'serial —'}</span>
            <span className="status-active-chip">
              {active.job_id
                ? <Badge tone={step.tone} icon={step.icon}>{step.label}</Badge>
                : <Badge tone="good" icon="check">空闲</Badge>}
            </span>
            {needsPhysical ? <Badge tone="danger" icon="alert">需要人工物理重启</Badge> : null}
            {snapshot.state === 'absent' ? <Badge tone="idle" icon="plug">设备未连接</Badge> : null}
          </div>
          <div className="status-title-line" aria-label="设备电量">
            {battery ? <>
              <Badge tone={battery.blocks_enqueue ? 'danger' : 'idle'}>
                电量 {battery.level}%{battery.blocks_enqueue ? ' · 暂停接单和开跑' : ''}
              </Badge>
              <small className="muted">最近实测 {fmtTime(battery.at, { date: true })}</small>
            </> : <small className="muted">暂无电量读数</small>}
          </div>
          <span className="status-sub mono">
            vidpid {view.vidpid || '—'} · USB {view.usb_state || '—'} · 自 {fmtTime(snapshot.since, { date: true })} 起{' '}
            <b>{fmtDuration(snapshot.duration_s)}</b>
            {lastRefresh ? <span className="status-refresh">更新 {fmtTime(lastRefresh, { seconds: true })}</span> : null}
          </span>
        </div>
      </div>

      <div className="status-facts">
        <span className="status-fact">
          <span className="status-key">最后事件</span>
          <b className="mono" title={lastEvent}>{lastEvent}</b>
          <span className="muted">{fmtAgo(snapshot.at || snapshot.since)}</span>
        </span>
        <span className="status-fact">
          <span className="status-key">活跃轮次</span>
          {active.job_id ? (
            <>
              <b className="mono" title={active.job_id}>{active.job_id}</b>
              <Badge tone={step.tone} icon={step.icon}>{step.label}</Badge>
              {isDumping ? <span className="muted small mono">waiting_for_dump</span> : null}
              {active.lock_owner ? <span className="muted mono">锁 {active.lock_owner}</span> : null}
            </>
          ) : (
            <Badge tone="good" icon="check">空闲 · 无活跃轮次</Badge>
          )}
        </span>
        {lock && !(active.lock_owner && lock.owner === active.lock_owner) ? (
          <span className="status-fact status-fact-lock">
            <span className="status-key">设备锁</span>
            <b className="mono" title={`TTL ${lock.ttl_s || '—'}s`}>{lock.owner || '—'}</b>
          </span>
        ) : null}
      </div>

      <div className="status-counters" aria-label="队列计数">
        <Counter value={stats.pending} label="待运行" tone="warn" />
        <Counter value={stats.running} label="运行中" tone="info" />
        <Counter value={stats.done} label="完成" tone="good" />
        <Counter value={stats.failed} label="失败" tone="danger" />
        {stats.device_stuck ? <Counter value={stats.device_stuck} label="卡住" tone="danger" /> : null}
        {stats.recovered ? <Counter value={stats.recovered} label="恢复" tone="warn" /> : null}
      </div>
    </section>
  );
}
