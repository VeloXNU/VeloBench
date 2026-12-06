import { useMemo, useState } from 'react';
import { Icon } from './icons.jsx';
import { fmtAgo, jobDurationLabel, shortId, STATUS_META, stepMeta } from './format.js';
import { Badge, Empty, LineBadge, PriorityBadge, StatusBadge, VerdictBadge } from './ui.jsx';

const FILTERS = [
  { key: 'all', label: '全部' },
  { key: 'running', label: '运行' },
  { key: 'pending', label: '待' },
  { key: 'done', label: '完成' },
  { key: 'failed', label: '失败' },
  { key: 'attention', label: '关注' },
];

function matchesFilter(job, filter) {
  if (filter === 'all') return true;
  if (filter === 'attention') {
    return ['failed', 'device_stuck', 'recovered'].includes(job.status)
      || Boolean(job.verdict && job.verdict !== 'PASS');
  }
  if (filter === 'failed') return job.status === 'failed' || job.status === 'device_stuck';
  return job.status === filter;
}

function jobDesc(job) {
  return job.question || job.goal || job.notes || '';
}

function jobFpsChip(job) {
  const fps = job?.fps;
  if (!fps || !fps.has_data) return null;
  const mainFps = fps.active_fps ?? fps.avg_fps ?? fps.overall_fps;
  if (mainFps === null || mainFps === undefined) return null;
  const tone = fps.fsr_fault_beats > 0 ? 'warn' : (mainFps >= 60 ? 'good' : 'info');
  const label = fps.phases_count > 0
    ? `${Number(mainFps).toFixed(1)} FPS · ${fps.phases_count}p`
    : `${Number(mainFps).toFixed(1)} FPS`;
  const title = [
    fps.avg_fps != null ? `avg=${Number(fps.avg_fps).toFixed(1)}` : null,
    fps.active_fps != null ? `active=${Number(fps.active_fps).toFixed(1)}` : null,
    fps.peak_phase_fps != null ? `peak=${Number(fps.peak_phase_fps).toFixed(1)}` : (
      fps.peak_interval_fps != null ? `peak=${Number(fps.peak_interval_fps).toFixed(1)}` : null
    ),
    fps.total_swaps != null ? `sw=${fps.total_swaps}` : null,
    fps.phases_count ? `phases=${fps.phases_count}` : null,
  ].filter(Boolean).join(' · ');
  return <Badge tone={tone} compact title={title}>{label}</Badge>;
}

export function TaskList({ jobs, selectedJobId, onSelect, loading, runTag, now }) {
  const [limit, setLimit] = useState(50);
  const [filter, setFilter] = useState('all');
  const [query, setQuery] = useState('');

  const counts = useMemo(() => {
    const result = { all: jobs.length, running: 0, pending: 0, done: 0, failed: 0, attention: 0 };
    for (const job of jobs) {
      if (STATUS_META[job.status]) result[job.status] = (result[job.status] || 0) + 1;
      if (matchesFilter(job, 'attention')) result.attention += 1;
    }
    result.failed = jobs.filter((job) => job.status === 'failed' || job.status === 'device_stuck').length;
    return result;
  }, [jobs]);

  const visible = useMemo(() => {
    const needle = query.trim().toLowerCase();
    const rows = jobs.filter((job) => {
      if (!matchesFilter(job, filter)) return false;
      if (!needle) return true;
      const blob = `${job.id} ${job.run_tag || ''} ${job.agent || ''} ${job.source || ''}
        ${job.question || ''} ${job.goal || ''} ${job.notes || ''}`.toLowerCase();
      return blob.includes(needle);
    });
    // Most recent activity first (the queue API groups by status; the console
    // wants "what just happened" on top). ISO timestamps sort lexicographically.
    return rows.sort((a, b) => {
      const ta = a.updated_at || a.created_at || '';
      const tb = b.updated_at || b.created_at || '';
      if (ta === tb) return String(b.id).localeCompare(String(a.id));
      return ta < tb ? 1 : -1;
    });
  }, [jobs, filter, query]);

  if (loading && !jobs.length) {
    return (
      <aside className="tasklist">
        <div className="tasklist-head">
          <h2>任务</h2>
        </div>
        <Empty icon="loader">加载队列…</Empty>
      </aside>
    );
  }

  return (
    <aside className="tasklist">
      <div className="tasklist-head">
        <div className="tasklist-title-row">
          <h2>
            任务 <span className="count-pill">{jobs.length}</span>
            <span className="sort-hint" title="按最近一次更新/状态变化倒序">最新优先</span>
          </h2>
          <label className="task-search">
            <Icon name="search" size={12} />
            <input
              value={query}
              onChange={(event) => { setQuery(event.target.value); setLimit(50); }}
              placeholder="搜索 tag / 描述 / agent…"
              aria-label="搜索任务"
            />
          </label>
        </div>
        <div className="filter-row" role="group" aria-label="任务筛选">
          {FILTERS.map((item) => (
            <button
              key={item.key}
              type="button"
              className={`filter-btn${filter === item.key ? ' is-active' : ''}`}
              onClick={() => { setFilter(item.key); setLimit(50); }}
              aria-pressed={filter === item.key}
            >
              {item.label}
              <b>{counts[item.key] || 0}</b>
            </button>
          ))}
        </div>
      </div>

      <div className="tasklist-body">
        {visible.slice(0, limit).map((job) => {
          const selected = job.id === selectedJobId;
          const isRun = runTag && job.run_tag === runTag;
          const desc = jobDesc(job);
          const markers = job.marker_count ?? job.expected?.markers?.length ?? 0;
          return (
            <button
              key={job.id}
              type="button"
              className={`task-row${selected ? ' is-selected' : ''}${isRun ? ' is-run' : ''}`}
              onClick={() => onSelect(job.id, job.run_tag)}
              title={`${job.id}\n${desc || '(无描述)'}`}
              aria-label={`任务 ${job.run_tag || job.id}`}
            >
              <span className="task-line1">
                <StatusBadge status={job.status} compact />
                {job.status === 'running' && job.step_label ? (
                  <Badge tone={stepMeta(job.step, job.step_label).tone}
                         icon={stepMeta(job.step, job.step_label).icon}>{job.step_label}</Badge>
                ) : null}
                <span className="task-tag mono">{job.run_tag || '—'}</span>
                <LineBadge line={job.line} />
                <PriorityBadge priority={job.priority} band={job.priority_band} compact />
                <span className="task-spacer" />
                {job.verdict ? <VerdictBadge verdict={job.verdict} compact /> : null}
                <span className={`task-dur mono${job.status === 'running' ? ' is-running' : ''}`}>
                  {jobDurationLabel(job, now)}
                </span>
              </span>
              <span className={`task-desc${desc ? '' : ' is-empty'}`}>{desc || '（无描述）'}</span>
              <span className="task-line2">
                <span className="task-id mono" title={`job id: ${job.id}`}>#{shortId(job.id)}</span>
                <span>{job.agent || 'unknown'}</span>
                {markers ? <span>{markers} markers</span> : null}
                {jobFpsChip(job)}
                <span className="task-spacer" />
                <span>{fmtAgo(job.updated_at)}</span>
              </span>
            </button>
          );
        })}
        {visible.length > limit && (
          <button type="button" className="tbtn" onClick={() => setLimit(limit + 50)}>显示更多任务</button>
        )}
        {visible.length === 0 ? (
          <Empty icon={jobs.length ? 'search' : 'terminal'}>
            {jobs.length ? '没有匹配的任务' : '暂无任务'}
          </Empty>
        ) : null}
      </div>
    </aside>
  );
}
