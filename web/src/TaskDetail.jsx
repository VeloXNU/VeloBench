import { ArtifactPreview } from './ArtifactPreview.jsx';
import { useMemo, useState } from 'react';
import { Icon } from './icons.jsx';
import {
  basename,
  uniqueArtifacts,
  clampText,
  detailTimer,
  fmtAgo,
  fmtTime,
  humanSize,
  jobDurationLabel,
  jobInput,
  secondsBetween,
  shaShort,
  stateMeta,
  stepMeta,
} from './format.js';
import {
  Badge,
  CopyButton,
  Empty,
  LineBadge,
  PriorityBadge,
  StatusBadge,
  VerdictBadge,
} from './ui.jsx';
import { CameraPanel } from './CameraPanel.jsx';
import { FpsPanel } from './FpsPanel.jsx';
import { ScreenshotsPanel } from './ScreenshotsPanel.jsx';

// --------------------------------------------------------------- shared bits
const PHASE_PRIMARY_KEYS = [
  'state', 'result', 'owner', 'attempt', 'waited_s', 'duration_s', 'size',
  'sha256', 'error', 'stage', 'rounds', 'ok', 'intent', 'deadline_s',
];

function phaseExtras(phase) {
  return Object.entries(phase).filter(
    ([key, value]) => !['phase', 'at'].includes(key) && value !== null && value !== undefined,
  );
}

function phaseExtraLabel(key) {
  return {
    sha256: 'sha',
    waited_s: 'waited',
    duration_s: 'duration',
    deadline_s: 'deadline',
    attempt: 'attempt',
    autoreset_wait_s: 'wait',
  }[key] || key;
}

function phaseExtraText(key, value) {
  if (key === 'sha256') return shaShort(String(value), 12);
  if (key === 'size') return humanSize(value);
  if (['waited_s', 'duration_s', 'deadline_s', 'autoreset_wait_s'].includes(key)) {
    return `${value}s`;
  }
  if (key === 'ok') return value ? 'ok' : 'not ok';
  if (typeof value === 'object') {
    const raw = JSON.stringify(value);
    return raw.length > 40 ? `${raw.slice(0, 40)}…` : raw;
  }
  const text = String(value);
  return text.length > 42 ? `${text.slice(0, 42)}…` : text;
}

function phaseExtraValue(key, value) {
  if (key === 'sha256') {
    return (
      <span className="copy-inline">
        <span className="mono" title={String(value)}>{shaShort(value, 24)}</span>
        <CopyButton value={value} title="复制 sha256" />
      </span>
    );
  }
  if (key === 'size') return `${humanSize(value)} (${value} B)`;
  if (typeof value === 'object') return <span className="mono">{JSON.stringify(value)}</span>;
  return String(value);
}

export function PhasesTimeline({ phases }) {
  const list = Array.isArray(phases) ? phases : [];
  if (!list.length) return <Empty icon="terminal">暂无 phase 记录</Empty>;
  return (
    <ol className="phases">
      {list.map((phase, index) => {
        const previous = index > 0 ? list[index - 1] : null;
        const delta = previous ? secondsBetween(previous.at, phase.at) : null;
        const extras = phaseExtras(phase);
        const ordered = [...extras].sort(([a], [b]) => {
          const ai = PHASE_PRIMARY_KEYS.indexOf(a);
          const bi = PHASE_PRIMARY_KEYS.indexOf(b);
          return (ai === -1 ? 99 : ai) - (bi === -1 ? 99 : bi);
        });
        const summaryExtras = ordered.slice(0, 4);
        const hasDetail = ordered.length > 0;
        const head = (
          <>
            <span className="phase-index mono">{String(index + 1).padStart(2, '0')}</span>
            <span className="phase-dot" aria-hidden="true" />
            <span className="phase-main">
              <b className="mono">{phase.phase || '?'}</b>
              {summaryExtras.map(([key, value]) => (
                <span key={key} className="phase-chip" title={`${key}=${phaseExtraText(key, value)}`}>
                  {key === phase.phase ? null : (
                    <span className="phase-chip-key">{phaseExtraLabel(key)}</span>
                  )}
                  <span className="mono">{phaseExtraText(key, value)}</span>
                </span>
              ))}
              {ordered.length > summaryExtras.length ? (
                <span className="phase-more">+{ordered.length - summaryExtras.length}</span>
              ) : null}
            </span>
            <span className="phase-time mono" title={fmtTime(phase.at, { date: true, seconds: true })}>
              {fmtTime(phase.at, { seconds: true })}
            </span>
            <span className="phase-delta mono">{delta !== null ? detailTimer(delta) : '—'}</span>
            <span className="phase-chevron" aria-hidden="true">
              {hasDetail ? <Icon name="chevron" size={11} /> : null}
            </span>
          </>
        );
        return (
          <li key={`${phase.at || 'phase'}-${index}`} className="phase-item">
            {hasDetail ? (
              <details className="phase-details">
                <summary className="phase-row">{head}</summary>
                <div className="phase-detail-body">
                  <div className="phase-detail-grid">
                    {ordered.map(([key, value]) => (
                      <div key={key} className="phase-kv">
                        <span className="phase-kv-key">{key}</span>
                        <span className="phase-kv-value">{phaseExtraValue(key, value)}</span>
                      </div>
                    ))}
                  </div>
                </div>
              </details>
            ) : (
              <div className="phase-row">{head}</div>
            )}
          </li>
        );
      })}
    </ol>
  );
}

export function ArtifactsTable({ artifacts, runTag, deviceId }) {
  const [preview, setPreview] = useState(null);
  const rows = Array.isArray(artifacts) ? artifacts : [];
  if (!rows.length) return <Empty icon="file">无产物</Empty>;
  return (
    <div className="artifact-table" role="table" aria-label="产物列表">
      <div className="artifact-head" role="row">
        <span role="columnheader">名称</span>
        <span role="columnheader">类型</span>
        <span role="columnheader">大小</span>
        <span role="columnheader">sha256</span>
      </div>
      {rows.map((artifact, index) => {
        if (typeof artifact === 'string') {
          return (
            <div key={`${artifact}-${index}`} className="artifact-row" role="row">
              <span className="mono" role="cell">{basename(artifact)}</span>
              <span className="muted" role="cell">file</span>
              <span className="muted" role="cell">—</span>
              <span className="mono muted" role="cell">—</span>
            </div>
          );
        }
        const name = artifact.name || basename(artifact.path);
        const isScreenshot = artifact.kind === 'screenshot' && deviceId;
        const url = `/api/runs/${encodeURIComponent(runTag)}/artifacts/${encodeURIComponent(name)}`;
        const shotUrl = isScreenshot
          ? `/screenshots/${encodeURIComponent(deviceId)}/${encodeURIComponent(runTag)}/${encodeURIComponent(basename(name))}`
          : '';
        return (
          <div key={`${name}-${artifact.sha256 || index}`} className="artifact-row" role="row">
            <span className="artifact-name" role="cell">
              <Icon name="file" size={12} />
              <span className="mono" title={artifact.path || name}>{name}</span>
              {/\.(log|txt|jsonl?|csv)$/i.test(name)
                ? <button className="artifact-action" aria-label={`预览 ${name}`} onClick={() => setPreview({ name, url, runTag, size: artifact.size })}>预览</button>
                : isScreenshot
                  ? <a className="artifact-action" aria-label={`查看 ${name}`} href={shotUrl} target="_blank" rel="noreferrer">查看</a>
                  : <a className="artifact-action" aria-label={`下载 ${name}`} href={url} download>下载</a>}
            </span>
            <span role="cell"><span className="badge tone-idle">{artifact.kind || 'file'}</span></span>
            <span className="mono" role="cell">{humanSize(artifact.size)}</span>
            <span className="artifact-sha" role="cell">
              {artifact.sha256 ? (
                <span className="copy-inline">
                  <span className="mono" title={artifact.sha256}>{shaShort(artifact.sha256, 14)}</span>
                  <CopyButton value={artifact.sha256} title="复制 sha256" />
                </span>
              ) : <span className="muted">—</span>}
            </span>
          </div>
        );
      })}
      {preview && preview.runTag === runTag &&
        <ArtifactPreview file={preview} onClose={() => setPreview(null)} />}
    </div>
  );
}

export function SummaryGrid({ summary, job }) {
  if (!summary || typeof summary !== 'object') {
    return <Empty icon="activity">暂无 summary（任务尚未回写结果）</Empty>;
  }
  let markers = summary.markers_found || [];
  if (markers && !Array.isArray(markers)) {
    markers = Object.entries(markers).filter(([, value]) => value).map(([key]) => key);
  }
  const { markers: expected, mustAbsent } = jobInput(job);
  const observed = job?.evidence?.markers || job?.evidence?.hits || job?.evidence?.found;
  const measured = job?.evidence?.parser_ok !== false && (
    observed || markers.length || ['PASS', 'FAIL'].includes(job?.verdict) || job?.rule === 'J5'
  );
  const names = [...new Set([...expected, ...mustAbsent, ...Object.keys(summary.log_checks || {}), ...markers])];
  const dump = summary.dump && typeof summary.dump === 'object' ? summary.dump : {};
  const extra = Object.entries(summary).filter(
    ([key]) => !['markers_found', 'log_checks', 'panic', 'edl_delay_s', 'post_state', 'dump'].includes(key),
  );
  return (
    <>
      <div className="summary-grid">
        <div className="summary-cell span-2">
          <span className="summary-key">标记结果</span>
          <span className="marker-list">
            {names.map((marker) => {
              const isLog = marker.startsWith('log:');
              const line = summary.log_checks?.[marker];
              const known = isLog ? line != null : measured;
              const hit = isLog ? Boolean(line) : observed ? Boolean(observed[marker]) : markers.includes(marker);
              const forbidden = mustAbsent.includes(marker);
              const tone = known ? (hit !== forbidden ? 'good' : 'danger') : 'warn';
              return <Badge key={marker} tone={tone}>{marker} · {forbidden ? '禁止出现 · ' : ''}{known ? (hit ? '命中' : '未命中') : '未确认'}{isLog && hit ? ` · 第 ${line} 行` : ''}</Badge>;
            })}
            {!names.length && <span className="muted">无标记记录</span>}
          </span>
        </div>
        <div className="summary-cell">
          <span className="summary-key">panic</span>
          {summary.panic ? <Badge tone="danger" icon="alert">PANIC</Badge> : <Badge tone="good" icon="check">无 panic</Badge>}
        </div>
        <div className="summary-cell">
          <span className="summary-key">edl_delay_s</span>
          <span className="summary-value">{summary.edl_delay_s === null || summary.edl_delay_s === undefined ? '—' : `${summary.edl_delay_s} s`}</span>
        </div>
        <div className="summary-cell">
          <span className="summary-key">post_state</span>
          <span className="summary-value">
            {summary.post_state
              ? <span className={`tone-text-${stateMeta(summary.post_state).tone}`}>{stateMeta(summary.post_state).code}</span>
              : '—'}
          </span>
        </div>
        <div className="summary-cell">
          <span className="summary-key">dump.size</span>
          <span className="summary-value">{humanSize(dump.size)}</span>
        </div>
        <div className="summary-cell span-2">
          <span className="summary-key">dump.sha256</span>
          <span className="summary-value">
            {dump.sha256 ? (
              <span className="copy-inline">
                <span className="mono" title={dump.sha256}>{shaShort(dump.sha256, 28)}</span>
                <CopyButton value={dump.sha256} title="复制 dump sha256" />
              </span>
            ) : '—'}
          </span>
        </div>
      </div>
      {extra.length ? (
        <details className="raw-block">
          <summary>其他 summary 字段（{extra.length}）</summary>
          <pre>{JSON.stringify(Object.fromEntries(extra), null, 1)}</pre>
        </details>
      ) : null}
    </>
  );
}

export function EvidenceBlock({ evidence }) {
  if (!evidence) return <Empty icon="file">无证据（本轮未回写 evidence）</Empty>;
  return (
    <details className="raw-block">
      <summary>evidence JSON</summary>
      <pre>{JSON.stringify(evidence, null, 1)}</pre>
    </details>
  );
}

function EvidenceSummary({ job }) {
  const summary = job.summary && typeof job.summary === 'object' ? job.summary : {};
  const evidence = job.evidence && typeof job.evidence === 'object' ? job.evidence : null;
  const markers = evidence && evidence.markers && typeof evidence.markers === 'object'
    ? evidence.markers : null;
  let found = Array.isArray(summary.markers_found) ? summary.markers_found : [];
  if (!found.length && markers) {
    found = Object.entries(markers).filter(([, value]) => value).map(([key]) => key);
  }
  const total = new Set([...Object.keys(markers || {}), ...Object.keys(summary.log_checks || {}), ...found]).size;
  const dump = summary.dump && typeof summary.dump === 'object'
    ? summary.dump : ((evidence && evidence.dump) || {});
  const panic = summary.panic !== undefined ? summary.panic
    : (evidence && evidence.panic);
  const postState = summary.post_state || (evidence && evidence.post_state) || job.post_state;
  const hasEvidence = Boolean(evidence || summary.markers_found || dump.sha256);

  return (
    <div className={`evidence-strip${hasEvidence ? '' : ' is-empty'}`}>
      <span className="evidence-head"><Icon name="shield" size={13} />证据</span>
      {hasEvidence ? (
        <>
          <span className="evidence-item">
            markers <b>{found.length}/{total || found.length}</b>
          </span>
          <span className="evidence-item">
            panic {panic ? <Badge tone="danger" icon="alert">PANIC</Badge>
              : <Badge tone="good" icon="check">无 panic</Badge>}
          </span>
          <span className="evidence-item">
            post_state {postState
              ? <span className={`tone-text-${stateMeta(postState).tone}`}>{stateMeta(postState).code}</span>
              : '—'}
          </span>
          <span className="evidence-item">
            dump {dump.sha256 ? (
              <span className="copy-inline">
                <span className="mono" title={dump.sha256}>{shaShort(dump.sha256, 14)}</span>
                <CopyButton value={dump.sha256} title="复制 dump sha256" />
              </span>
            ) : '—'}
            <span className="muted">{humanSize(dump.size)}</span>
          </span>
        </>
      ) : (
        <span className="muted">无证据（本轮未回写 evidence）</span>
      )}
    </div>
  );
}

function KV({ label, children, wide = false, mono = false }) {
  return (
    <div className={`kv${wide ? ' kv-wide' : ''}`}>
      <span className="kv-key">{label}</span>
      <span className={`kv-value${mono ? ' mono' : ''}`}>{children}</span>
    </div>
  );
}

function Block({ icon, title, meta, children, open = true, className = '' }) {
  return (
    <details className={`detail-block${className ? ` ${className}` : ''}`} open={open}>
      <summary>
        <Icon name={icon} size={13} />
        <span className="block-title">{title}</span>
        {meta ? <span className="block-meta">{meta}</span> : null}
        <span className="block-chevron"><Icon name="chevron" size={12} /></span>
      </summary>
      <div className="detail-block-body">{children}</div>
    </details>
  );
}

// ------------------------------------------------------------------- content
function InputContent({ job }) {
  const input = jobInput(job);
  return (
    <div className="kv-grid">
      {job.question ? <KV wide label="question">{job.question}</KV> : null}
      {job.goal ? <KV wide label="goal">{job.goal}</KV> : null}
      {job.notes ? <KV wide label="notes">{job.notes}</KV> : null}
      <KV label="image" wide mono>
        <span className="copy-inline">
          <span className="filename" title={job.image || ''}>{basename(job.image)}</span>
          {job.image ? <CopyButton value={job.image} title="复制镜像路径" /> : null}
        </span>
        {job.image ? <span className="muted small block">{job.image}</span> : null}
      </KV>
      <KV label="image_sha256" mono>
        {job.image_sha256 ? (
          <span className="copy-inline">
            <span title={job.image_sha256}>{shaShort(job.image_sha256, 18)}</span>
            <CopyButton value={job.image_sha256} title="复制镜像 sha256" />
          </span>
        ) : '—'}
      </KV>
      <KV label="line / priority">
        <LineBadge line={job.line} />
        <PriorityBadge priority={job.priority} band={job.priority_band} />
      </KV>
      <KV label="agent / source">
        {job.agent || '—'}
        {job.source && job.source !== job.agent ? <span className="muted"> · {job.source}</span> : null}
      </KV>
      <KV label="created_at">{fmtTime(job.created_at, { date: true, seconds: true })}</KV>
      <KV label="timeout / edl_wait">
        {job.timeout_s ? `${job.timeout_s}s` : '—'} / {job.edl_wait_s ? `${job.edl_wait_s}s` : '—'}
      </KV>
      <KV label="channels">{input.channels.length ? input.channels.join(', ') : '—'}</KV>
      <KV label="wdt">
        {job.wdt ? (
          <span className="mono">
            {job.wdt.bark || job.wdt.bark_ms || '—'}/{job.wdt.bite || job.wdt.bite_ms || '—'}
            {job.wdt.debug ? ' (debug)' : ''}
          </span>
        ) : '—'}
      </KV>
      <KV label="expected.markers" wide>
        <span className="marker-list">
          {input.markers.length
            ? input.markers.map((marker) => <span key={marker} className="badge tone-idle">{marker}</span>)
            : <span className="muted">—</span>}
        </span>
      </KV>
      {input.mustAbsent.length ? (
        <KV label="must_absent" wide>
          <span className="marker-list">
            {input.mustAbsent.map((marker) => (
              <span key={marker} className="badge tone-idle">{marker}</span>
            ))}
          </span>
        </KV>
      ) : null}
      {job.parser ? <KV wide label="parser" mono>{job.parser}</KV> : null}
    </div>
  );
}

function ProcessContent({ job }) {
  return (
    <>
      <PhasesTimeline phases={job.phases} />
      <EvidenceSummary job={job} />
      <div className="kv-grid compact">
        <KV label="preflight_state">
          {job.preflight_state
            ? <span className={`tone-text-${stateMeta(job.preflight_state).tone}`}>{stateMeta(job.preflight_state).code}</span>
            : '—'}
        </KV>
        <KV label="post_state">
          {job.post_state
            ? <span className={`tone-text-${stateMeta(job.post_state).tone}`}>{stateMeta(job.post_state).code}</span>
            : '—'}
        </KV>
        <KV label="attempts">{job.attempts ?? 0}</KV>
        <KV label="window_missed">{job.window_missed ? <Badge tone="warn">true</Badge> : <span className="muted">false</span>}</KV>
        <KV label="recovery_events">
          {Array.isArray(job.recovery_events) && job.recovery_events.length ? `${job.recovery_events.length} 条` : '—'}
        </KV>
        {job.orphan_dump ? <KV wide label="orphan_dump" mono>{JSON.stringify(job.orphan_dump)}</KV> : null}
      </div>
      <EvidenceBlock evidence={job.evidence} />
    </>
  );
}

function OutputContent({ job }) {
  const running = job.status === 'running' || job.status === 'pending';
  return (
    <>
      <div className="verdict-line">
        <VerdictBadge verdict={job.verdict} big />
        {job.status === 'recovered' ? <Badge tone="warn">recovered</Badge> : null}
        {job.tag_mismatch ? <Badge tone="danger" icon="alert">TAG_MISMATCH</Badge> : null}
        {job.finished_at ? <span className="muted small">finished {fmtTime(job.finished_at, { date: true, seconds: true })}</span> : null}
      </div>
      <SummaryGrid job={job} summary={job.summary} />
      {running ? (
        <Empty icon="loader">任务运行中：result 回写后 verdict / summary / artifacts 会自动出现</Empty>
      ) : null}
    </>
  );
}

const BLOCKS = [
  { key: 'input', title: '输入 Input', icon: 'download' },
  { key: 'fps', title: '帧率与 Swap FPS', icon: 'activity' },
  { key: 'process', title: '过程 Process', icon: 'activity' },
  { key: 'screenshots', title: '无损截屏 Screenshots', icon: 'phone' },
  { key: 'camera', title: '屏幕帧 Camera', icon: 'camera' },
  { key: 'output', title: '输出 Output', icon: 'shield' },
  { key: 'artifacts', title: '产物 Artifacts', icon: 'file' },
];

const BLOCK_BY_KEY = Object.fromEntries(BLOCKS.map((block) => [block.key, block]));

export function TaskDetail({ job, loading, onOpenRun, now, active, deviceId }) {
  const phasesCount = job?.phases?.length || 0;
  const artifacts = uniqueArtifacts(job?.artifacts);
  const artifactsCount = artifacts.length;
  const screenshotsCount = artifacts.filter((a) => a && typeof a === 'object' && a.kind === 'screenshot').length;
  const fpsSummary = job?.fps || job?.summary?.fps || job?.evidence?.fps || null;
  const fpsPhases = job?.fps_phases || job?.evidence?.fps_phases || fpsSummary?.phases || [];
  const activeStep = active && active.job_id && active.job_id === job?.id
    ? stepMeta(active.step, active.step_label) : null;
  const terminal = ['done', 'failed', 'device_stuck', 'cancelled', 'recovered'].includes(job?.status);
  const order = terminal
    ? ['output', 'fps', 'process', 'screenshots', 'camera', 'input', 'artifacts']
    : ['process', 'fps', 'screenshots', 'camera', 'input', 'output', 'artifacts'];
  const openMap = {
    output: terminal,
    fps: Boolean(fpsSummary?.has_data || fpsPhases.length),
    process: false,
    screenshots: true,
    camera: true,
    input: !terminal,
    artifacts: artifactsCount > 0,
  };
  const fpsMeta = useMemo(() => {
    if (!fpsSummary?.has_data && !fpsPhases.length) return '';
    const v = fpsSummary?.active_fps ?? fpsSummary?.avg_fps ?? fpsSummary?.overall_fps;
    const parts = [];
    if (v != null) parts.push(`${Number(v).toFixed(1)} FPS`);
    if (fpsPhases.length) parts.push(`${fpsPhases.length} phases`);
    else if (fpsSummary?.total_swaps != null) parts.push(`${fpsSummary.total_swaps} swaps`);
    return parts.join(' · ');
  }, [fpsSummary, fpsPhases]);
  const meta = useMemo(() => ({
    input: job?.image ? basename(job.image) : '',
    fps: fpsMeta,
    process: phasesCount ? `${phasesCount} phases` : '',
    screenshots: screenshotsCount ? `${screenshotsCount} 张` : '',
    output: job?.verdict || (job?.reason ? 'reason' : ''),
    artifacts: artifactsCount ? `${artifactsCount} 个文件` : '',
  }), [job?.image, fpsMeta, phasesCount, screenshotsCount, job?.verdict, job?.reason, artifactsCount]);

  if (!job) {
    return (
      <div className="detail-pane">
        <Empty icon="terminal">{loading ? '正在加载任务…' : '左侧选择一个任务查看输入 / 过程 / 输出'}</Empty>
      </div>
    );
  }

  return (
    <div className="detail-pane">
      <header className="detail-head">
        <div className="detail-title-row">
          <StatusBadge status={job.status} />
          {job.verdict ? <VerdictBadge verdict={job.verdict} /> : null}
          <span className="detail-tag mono" title="run_tag">{job.run_tag || '—'}</span>
          {job.run_tag ? <CopyButton value={job.run_tag} title="复制 run_tag" /> : null}
          <span className="muted small mono detail-jobid" title={job.id}>job {job.id}</span>
          <CopyButton value={job.id} title="复制 job id" />
          <span className="spacer" />
          {job.run_tag ? (
            <button type="button" className="tbtn" onClick={() => onOpenRun(job.run_tag)} title="打开 run 详情页（可收藏）">
              <Icon name="arrow-right" size={12} />
              <span>run 详情</span>
            </button>
          ) : null}
        </div>
        <div className="detail-sub-row">
          {activeStep ? <Badge tone={activeStep.tone} icon={activeStep.icon}>{activeStep.label}</Badge> : null}
          <LineBadge line={job.line} />
          <PriorityBadge priority={job.priority} band={job.priority_band} />
          <span className="muted">{job.agent || 'unknown'}{job.source && job.source !== job.agent ? ` · ${job.source}` : ''}</span>
          <span className="muted">创建 {fmtTime(job.created_at, { seconds: true })}</span>
          <span className="muted">更新 {fmtAgo(job.updated_at)}</span>
          <span className={job.status === 'running' ? 'task-dur is-running' : 'muted'}>{jobDurationLabel(job, now)}</span>
          {job.attempts ? <span className="muted">attempts {job.attempts}</span> : null}
        </div>
        {job.reason ? <p className="detail-reason" title={job.reason}>{clampText(job.reason, 220)}</p> : null}
      </header>

      <div className="detail-body">
        {order.map((key) => {
          const block = BLOCK_BY_KEY[key];
          return (
            <Block
              key={block.key}
              icon={block.icon}
              title={block.title}
              meta={meta[block.key]}
              open={openMap[block.key]}
            >
              {block.key === 'input' ? <InputContent job={job} /> : null}
              {block.key === 'fps' ? <FpsPanel fps={fpsSummary} fpsPhases={fpsPhases} /> : null}
              {block.key === 'process' ? <ProcessContent job={job} /> : null}
              {block.key === 'screenshots' ? <ScreenshotsPanel deviceId={deviceId} runTag={job.run_tag} /> : null}
              {block.key === 'camera' ? <CameraPanel deviceId={deviceId} runTag={job.run_tag} /> : null}
              {block.key === 'output' ? <OutputContent job={job} /> : null}
              {block.key === 'artifacts' ? <ArtifactsTable runTag={job.run_tag} deviceId={deviceId} artifacts={artifacts} /> : null}
            </Block>
          );
        })}
      </div>
    </div>
  );
}
