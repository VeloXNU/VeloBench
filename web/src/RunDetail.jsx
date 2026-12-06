import { Icon } from './icons.jsx';
import {
  uniqueArtifacts,
  clampText,
  fmtAgo,
  fmtTime,
  humanSize,
  jobDurationLabel,
  jobInput,
  shaShort,
} from './format.js';
import {
  ArtifactsTable,
  EvidenceBlock,
  PhasesTimeline,
  SummaryGrid,
} from './TaskDetail.jsx';
import { CameraPanel } from './CameraPanel.jsx';
import { FpsPanel } from './FpsPanel.jsx';
import { ScreenshotsPanel } from './ScreenshotsPanel.jsx';
import {
  Badge,
  CopyButton,
  Empty,
  LineBadge,
  PriorityBadge,
  StatusBadge,
  VerdictBadge,
} from './ui.jsx';

function Row({ label, children, wide = false, mono = false }) {
  return (
    <div className={`kv${wide ? ' kv-wide' : ''}`}>
      <span className="kv-key">{label}</span>
      <span className={`kv-value${mono ? ' mono' : ''}`}>{children}</span>
    </div>
  );
}

function Block({ icon, title, meta, children, open = true }) {
  return (
    <details className="detail-block" open={open}>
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

export function RunDetail({ entry, job, deviceId, loading, onBackToDevice, now }) {
  if (loading) {
    return (
      <div className="detail-pane">
        <Empty icon="loader">正在加载 run…</Empty>
      </div>
    );
  }
  if (!entry) {
    return (
      <div className="detail-pane">
        <Empty icon="alert">未找到该 run_tag（可能尚未归档）</Empty>
      </div>
    );
  }

  // TagStore keeps verdict/summary; the live job keeps the human reason.
  const artifacts = uniqueArtifacts(entry.artifacts);
  const reason = entry.reason || job?.reason || '';
  const inProgress = Boolean(entry.in_progress);
  const latestPhase = job?.phases?.length ? job.phases[job.phases.length - 1] : null;
  const fpsSummary = entry.fps || job?.fps || entry.summary?.fps || job?.summary?.fps || entry.evidence?.fps || job?.evidence?.fps;
  const fpsPhases = entry.fps_phases || job?.fps_phases || entry.evidence?.fps_phases || job?.evidence?.fps_phases || fpsSummary?.phases || [];
  const fpsMeta = fpsSummary?.has_data
    ? [
      fpsSummary.active_fps != null ? `Active ${Number(fpsSummary.active_fps).toFixed(1)}` : null,
      fpsSummary.avg_fps != null ? `Avg ${Number(fpsSummary.avg_fps).toFixed(1)}` : null,
      fpsPhases.length ? `${fpsPhases.length} phases` : `${fpsSummary.total_swaps ?? 0} swaps`,
    ].filter(Boolean).join(' · ')
    : '';

  return (
    <div className="detail-pane">
      <header className="detail-head">
        <div className="detail-title-row">
          {inProgress
            ? <Badge tone="info" icon="activity"><b>运行中</b> 未归档</Badge>
            : <VerdictBadge verdict={entry.verdict} big />}
          <span className="detail-tag mono" title="run_tag">{entry.run_tag}</span>
          <CopyButton value={entry.run_tag} title="复制 run_tag" />
          {entry.tag_mismatch ? <Badge tone="danger" icon="alert">TAG_MISMATCH</Badge> : null}
          <span className="spacer" />
          <button type="button" className="tbtn" onClick={onBackToDevice} title="返回设备任务列表">
            <Icon name="arrow-left" size={12} />
            <span>返回任务列表</span>
          </button>
        </div>
        <div className="detail-sub-row">
          {deviceId ? (
            <span className="muted">设备 <b className="mono">{deviceId}</b></span>
          ) : null}
          {entry.job_id ? (
            <span className="muted mono" title={entry.job_id}>
              job {entry.job_id} <CopyButton value={entry.job_id} title="复制 job id" />
            </span>
          ) : null}
          {job?.created_at ? <span className="muted">入队 {fmtTime(job.created_at, { seconds: true })}</span> : null}
          {job?.started_at ? <span className="muted">开跑 {fmtTime(job.started_at, { seconds: true })}</span> : null}
          <span className="muted">{inProgress ? '创建' : '归档'} {fmtTime(entry.created_at, { date: true, seconds: true })}</span>
          <span className="muted">{fmtAgo(entry.created_at)}</span>
          {job ? <StatusBadge status={job.status} compact /> : null}
          {job ? <LineBadge line={job.line} /> : null}
          {job ? <PriorityBadge priority={job.priority} band={job.priority_band} compact /> : null}
          {job ? <span className="muted">{jobDurationLabel(job, now)}</span> : null}
        </div>
        {entry.tag_mismatch ? (
          <div className="inline-banner tone-danger">
            <Icon name="alert" size={14} />
            <span>
              TAG_MISMATCH · task 从 dump 解析的 run_tag 与 job 预期不一致，verdict 按 INCONCLUSIVE 处理，
              产物按实际 tag 归档。
            </span>
          </div>
        ) : null}
        {inProgress ? (
          <div className="inline-banner tone-info">
            <Icon name="activity" size={14} />
            <span>
              运行中 · 尚未归档：下面是当前 job 的实时阶段与摄像头帧；任务结束后本页会自动切换为正式 run。
            </span>
          </div>
        ) : null}
      </header>

      <div className="detail-body">
        <Block icon="shield" title="摘要 Summary" meta={entry.verdict || (inProgress ? '运行中 · 未归档' : '无判定')}>
          <div className="verdict-line">
            {inProgress
              ? <Badge tone="info" icon="activity"><b>运行中</b> 未归档</Badge>
              : <VerdictBadge verdict={entry.verdict} big />}
            {entry.job_status ? <StatusBadge status={entry.job_status} compact /> : null}
          </div>
          {reason ? <p className="reason-block">{reason}</p>
            : <Empty icon="help">{inProgress ? '运行中，暂无 reason（result 回写后归档）' : '该 run 没有记录 reason'}</Empty>}
          {inProgress ? (
            <div className="kv-grid compact">
              <Row label="当前阶段">
                {latestPhase
                  ? <span className="mono">{latestPhase.phase}</span>
                  : <span className="muted">—</span>}
                <span className="muted">{job?.phases?.length || 0} phases</span>
              </Row>
              <Row label="最近更新">{fmtTime(job?.updated_at, { date: true, seconds: true })}</Row>
              <Row label="耗时">{job ? jobDurationLabel(job, now) : '—'}</Row>
              <Row label="归档状态"><Badge tone="info">未归档</Badge></Row>
            </div>
          ) : null}
          <SummaryGrid job={job} summary={entry.summary || job?.summary} />
          <div className="kv-grid compact">
            <Row label="run_tag" mono>{entry.run_tag}</Row>
            <Row label="device" mono>{entry.device_id || '—'}</Row>
            <Row label="job_id" mono>{entry.job_id || '—'}</Row>
            <Row label="tag_mismatch">
              {entry.tag_mismatch ? <Badge tone="danger">true</Badge> : <span className="muted">false</span>}
            </Row>
            <Row label="created_at">{fmtTime(entry.created_at, { date: true, seconds: true })}</Row>
            <Row label="path" mono wide>{entry.path || (inProgress ? '运行中，未归档' : '—')}</Row>
          </div>
        </Block>

        <Block icon="activity" open={false} title="过程 Process" meta={job ? `${job.phases?.length || 0} phases` : '未关联 job'}>
          {job ? <PhasesTimeline phases={job.phases} /> : <Empty icon="terminal">该 run 没有关联的 phase 记录</Empty>}
          <EvidenceBlock evidence={job?.evidence} />
        </Block>

        <Block
          icon="phone"
          title="无损截屏 Screenshots"
          meta={artifacts.filter((a) => a && typeof a === 'object' && a.kind === 'screenshot').length ? `${artifacts.filter((a) => a && typeof a === 'object' && a.kind === 'screenshot').length} 张` : ''}
          open
        >
          <ScreenshotsPanel deviceId={deviceId || entry.device_id} runTag={entry.run_tag} />
        </Block>

        <Block icon="camera" title="屏幕帧 Camera" open>
          <CameraPanel deviceId={deviceId || entry.device_id} runTag={entry.run_tag} />
        </Block>

        <Block icon="activity" title="帧率与 Swap 指标 FPS" meta={fpsMeta} open>
          <FpsPanel fps={fpsSummary} fpsPhases={fpsPhases} />
        </Block>

        <Block icon="download" title="输入 Input" meta={job ? (job.image ? job.image.split(/[\\/]/).pop() : '') : '不可用'} open={Boolean(job)}>
          {job ? (
            <div className="kv-grid">
              {job.question ? <Row label="question" wide>{job.question}</Row> : null}
              <Row label="line / priority">
                <LineBadge line={job.line} />
                <PriorityBadge priority={job.priority} band={job.priority_band} />
              </Row>
              <Row label="agent">{job.agent || '—'}</Row>
              <Row label="image" wide mono>{job.image || '—'}</Row>
              <Row label="image_sha256" wide mono>{job.image_sha256 ? shaShort(job.image_sha256, 28) : '—'}</Row>
              <Row label="expected.markers" wide>
                <span className="marker-list">
                  {(jobInput(job).markers || []).map((marker) => (
                    <span key={marker} className="badge tone-idle">{marker}</span>
                  ))}
                  {!(jobInput(job).markers || []).length ? <span className="muted">—</span> : null}
                </span>
              </Row>
              <Row label="channels">{jobInput(job).channels.join(', ') || '—'}</Row>
            </div>
          ) : <Empty icon="download">未找到关联任务，只能查看产物</Empty>}
        </Block>

        <Block
          icon="file"
          title="产物 Artifacts"
          meta={artifacts.length ? `${artifacts.length} 个 · ${humanSize(artifacts.reduce((sum, item) => sum + (Number(item.size) || 0), 0))}` : ''}
        >
          <ArtifactsTable runTag={entry.run_tag} deviceId={deviceId || entry.device_id} artifacts={artifacts} />
        </Block>
      </div>
    </div>
  );
}
