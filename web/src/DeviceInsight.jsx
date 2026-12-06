import { Icon } from './icons.jsx';
import { eventText, fmtAgo, fmtTime, stateMeta } from './format.js';
import { Empty, StateDot, VerdictBadge } from './ui.jsx';

export function DeviceInsight({ view, onOpenRun }) {
  const snapshot = view?.state_snapshot || {};
  const allEvents = Array.isArray(snapshot.events) ? snapshot.events : [];
  const events = allEvents.slice(-9).reverse();
  const jobs = view?.queue?.jobs || [];
  const runs = jobs
    .filter((job) => job.run_tag && job.verdict)
    .sort((a, b) => String(b.updated_at || '').localeCompare(String(a.updated_at || '')))
    .slice(0, 8);

  return (
    <details className="insight-fold">
      <summary>设备状态事件 · 最近归档</summary>
    <section className="insight" aria-label="设备状态事件与最近 run">
      <div className="insight-col">
        <h3>
          <Icon name="activity" size={13} />
          <span>设备状态事件</span>
          <span className="muted small">{events.length} / {allEvents.length} 条</span>
        </h3>
        <ol className="insight-events">
          {events.map((event, index) => {
            const meta = stateMeta(event.state || 'other');
            const text = [eventText(event.event), event.action && event.action !== eventText(event.event) ? event.action : '']
              .filter(Boolean).join(' · ');
            return (
              <li key={`${event.at || index}-${index}`}>
                <span className="ie-time mono">{fmtTime(event.at, { seconds: true })}</span>
                <StateDot state={event.state} size={7} />
                <b className={`tone-text-${meta.tone}`}>{event.state}</b>
                <span className="ie-event mono">{text || '—'}</span>
                {event.source ? <span className="muted small ie-source">{event.source}</span> : null}
              </li>
            );
          })}
          {events.length === 0 ? <li className="muted">暂无状态事件</li> : null}
        </ol>
      </div>
      <div className="insight-col">
        <h3>
          <Icon name="file" size={13} />
          <span>最近 run</span>
          <span className="muted small">点击打开归档详情</span>
        </h3>
        <div className="insight-runs">
          {runs.map((job) => (
            <button
              key={job.run_tag}
              type="button"
              className="insight-run"
              onClick={() => onOpenRun(job.run_tag)}
              title={job.question || job.goal || job.run_tag}
            >
              <VerdictBadge verdict={job.verdict} compact />
              <span className="mono">{job.run_tag}</span>
              <span className="muted small">{fmtAgo(job.updated_at)}</span>
            </button>
          ))}
          {runs.length === 0 ? <Empty icon="file">暂无已归档 run</Empty> : null}
        </div>
      </div>
    </section>
    </details>
  );
}
