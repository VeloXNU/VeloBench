// Pure formatting helpers shared by every view (no DOM, unit-testable).

const TS_PATTERNS = [
  /^(\d{4}-\d{2}-\d{2})T(\d{2}:\d{2}:\d{2})([+-]\d{2})(\d{2})$/,
];

export function parseTs(value) {
  if (value === null || value === undefined || value === '') return null;
  if (typeof value === 'number') {
    const date = new Date(value * 1000);
    return Number.isNaN(date.getTime()) ? null : date;
  }
  let text = String(value).trim();
  const match = text.match(TS_PATTERNS[0]);
  if (match) text = `${match[1]}T${match[2]}${match[3]}:${match[4]}`;
  const date = new Date(text);
  return Number.isNaN(date.getTime()) ? null : date;
}

export function fmtTime(value, { seconds = false, date = false } = {}) {
  const ts = parseTs(value);
  if (!ts) return '—';
  const pad = (n) => String(n).padStart(2, '0');
  const clock = `${pad(ts.getHours())}:${pad(ts.getMinutes())}${seconds ? `:${pad(ts.getSeconds())}` : ''}`;
  if (!date) return clock;
  return `${pad(ts.getMonth() + 1)}-${pad(ts.getDate())} ${clock}`;
}

export function fmtAgo(value) {
  const ts = parseTs(value);
  if (!ts) return '—';
  const seconds = Math.max(0, Math.floor((Date.now() - ts.getTime()) / 1000));
  if (seconds < 5) return '刚刚';
  if (seconds < 60) return `${seconds}s 前`;
  if (seconds < 3600) return `${Math.floor(seconds / 60)}m 前`;
  if (seconds < 86400) {
    const hours = Math.floor(seconds / 3600);
    const minutes = Math.floor((seconds % 3600) / 60);
    return minutes ? `${hours}h${minutes}m 前` : `${hours}h 前`;
  }
  return `${Math.floor(seconds / 86400)}d 前`;
}

export function fmtDuration(totalSeconds) {
  if (totalSeconds === null || totalSeconds === undefined || Number.isNaN(Number(totalSeconds))) return '—';
  let total = Math.max(0, Math.floor(Number(totalSeconds)));
  if (total < 60) return `${total}s`;
  if (total < 3600) return `${Math.floor(total / 60)}m${String(total % 60).padStart(2, '0')}s`;
  if (total < 86400) {
    const hours = Math.floor(total / 3600);
    const minutes = Math.floor((total % 3600) / 60);
    return minutes ? `${hours}h${String(minutes).padStart(2, '0')}m` : `${hours}h`;
  }
  const days = Math.floor(total / 86400);
  const hours = Math.floor((total % 86400) / 3600);
  return hours ? `${days}d${String(hours).padStart(2, '0')}h` : `${days}d`;
}

export function secondsBetween(from, to) {
  const a = parseTs(from);
  const b = parseTs(to);
  if (!a || !b) return null;
  return (b.getTime() - a.getTime()) / 1000;
}

export function humanSize(value) {
  const size = Number(value);
  if (!Number.isFinite(size) || size < 0) return '—';
  const units = ['B', 'KiB', 'MiB', 'GiB', 'TiB'];
  let index = 0;
  let amount = size;
  while (amount >= 1024 && index < units.length - 1) {
    amount /= 1024;
    index += 1;
  }
  if (index === 0) return `${Math.round(amount)} B`;
  return `${amount < 10 ? amount.toFixed(1) : Math.round(amount)} ${units[index]}`;
}

export function shaShort(sha, length = 12) {
  const text = sha ? String(sha) : '';
  if (!text) return '—';
  return text.length <= length ? text : `${text.slice(0, length)}…`;
}

export function basename(path) {
  if (!path) return '—';
  return String(path).split(/[\\/]/).pop() || String(path);
}

export function eventText(value) {
  if (value === null || value === undefined || value === '') return '—';
  if (typeof value === 'object') {
    const parts = [];
    for (const key of ['action', 'event', 'state']) {
      const item = value[key];
      if (item !== null && item !== undefined && item !== '' && !parts.includes(String(item))) {
        parts.push(String(item));
      }
    }
    return parts.length ? parts.join(' · ') : '—';
  }
  if (Array.isArray(value)) return value.join(', ') || '—';
  return String(value);
}

export function clampText(value, limit = 140) {
  const text = value === null || value === undefined ? '' : String(value);
  return text.length <= limit ? text : `${text.slice(0, limit)}…`;
}

export function shortId(id) {
  const text = id ? String(id) : '';
  if (!text) return '—';
  const tail = text.split('-').pop();
  return tail && tail.length <= 6 ? tail : text.slice(-6);
}

// ---------------------------------------------------------------- state model
export const STATE_META = {
  fastboot: { code: 'FASTBOOT', zh: '快速启动', tone: 'good', online: true },
  booting: { code: 'BOOTING', zh: '启动中', tone: 'info', online: true },
  edl: { code: 'EDL', zh: 'EDL 下载模式', tone: 'warn', online: true },
  edl_stuck: { code: 'EDL_STUCK', zh: 'EDL 卡住', tone: 'danger', online: true },
  android: { code: 'ANDROID', zh: 'Android 系统', tone: 'info', online: true },
  absent: { code: 'ABSENT', zh: '未连接', tone: 'idle', online: false },
  needs_physical: { code: 'NEEDS_PHYSICAL', zh: '需人工物理重启', tone: 'danger', online: true },
  other: { code: 'OTHER', zh: '其他', tone: 'idle', online: false },
};

export function stateMeta(state) {
  return STATE_META[state] || {
    code: String(state || 'other').toUpperCase(),
    zh: '未知状态',
    tone: 'idle',
    online: false,
  };
}

export const STATUS_META = {
  pending: { code: 'pending', short: '待运行', zh: '待运行', tone: 'warn', icon: 'clock' },
  running: { code: 'running', short: '运行', zh: '运行中', tone: 'info' },
  done: { code: 'done', short: '已完成', zh: '已完成', tone: 'idle', icon: 'check' },
  failed: { code: 'failed', short: '失败', zh: '失败', tone: 'danger' },
  device_stuck: { code: 'stuck', short: '卡住', zh: '卡住', tone: 'danger' },
  cancelled: { code: 'cancel', short: '取消', zh: '已取消', tone: 'idle' },
  recovered: { code: 'recover', short: '恢复', zh: '已恢复', tone: 'warn' },
};

export function statusMeta(status) {
  return STATUS_META[status] || {
    code: String(status || 'unknown'),
    zh: String(status || '未知'),
    tone: 'idle',
  };
}

export const VERDICT_META = {
  PASS: { code: 'PASS', short: 'PASS', zh: '通过', tone: 'good' },
  FAIL: { code: 'FAIL', short: 'FAIL', zh: '未通过', tone: 'danger' },
  INCONCLUSIVE: { code: 'INCONCLUSIVE', short: 'INC', zh: '未确认通过', tone: 'warn' },
  ERROR: { code: 'ERROR', short: 'ERR', zh: '执行错误', tone: 'danger' },
};

export function verdictMeta(verdict) {
  if (!verdict) return null;
  return VERDICT_META[String(verdict).toUpperCase()] || {
    code: String(verdict).toUpperCase(),
    zh: '',
    tone: 'idle',
  };
}

export const PRIORITY_BANDS = {
  urgent: { zh: '紧急', tone: 'danger' },
  A: { zh: 'A 线', tone: 'warn' },
  B: { zh: 'B 线', tone: 'info' },
  normal: { zh: '普通', tone: 'idle' },
};

export function priorityMeta(priority, band) {
  const key = band || (priority !== undefined && priority <= 9 ? 'urgent' : priority !== undefined && priority <= 19 ? 'A' : priority !== undefined && priority <= 29 ? 'B' : 'normal');
  const meta = PRIORITY_BANDS[key] || PRIORITY_BANDS.normal;
  return { code: `P${priority ?? '—'}`, zh: meta.zh, tone: meta.tone };
}

function jobTiming(job, nowMs) {
  if (!job) return null;
  const phases = job.phases || [];
  const started = parseTs(job.started_at) || parseTs(phases.find(p => p.phase === 'claimed')?.at);
  const retry = phases.findLast(p => p.phase === 'window_missed' && p.retry);
  const queuedAgain = retry && (!started || parseTs(retry.at) >= started)
    && phases.lastIndexOf(retry) > phases.findLastIndex(p => p.phase === 'claimed');
  const pending = job.status === 'pending';
  const running = job.status === 'running';
  const waiting = pending || (job.status === 'cancelled' && (!started || queuedAgain));
  const start = waiting ? parseTs(queuedAgain ? retry.at : job.created_at) : started;
  const end = pending || running ? new Date(nowMs) : parseTs(job.finished_at || job.updated_at);
  if (!start || !end) return null;
  const label = waiting ? '排队' : job.attempts > 1 ? '本次运行' : '运行';
  return { label, duration: fmtDuration((end - start) / 1000) };
}

export function jobDuration(job, nowMs = Date.now()) {
  return jobTiming(job, nowMs)?.duration ?? '—';
}

export function jobDurationLabel(job, nowMs = Date.now()) {
  const time = jobTiming(job, nowMs);
  return time ? `${time.label} ${time.duration}` : '—';
}

// Active-round stages are derived by the service (/api/.../active -> step+step_label).
export const ACTIVE_STEP_META = {
  pushing_image: { label: '推镜像', tone: 'info', icon: 'download' },
  waiting_edl: { label: '等 EDL', tone: 'warn', icon: 'clock' },
  dumping: { label: 'dump 中', tone: 'danger', icon: 'download' },
  resetting_android: { label: '复位回 Android', tone: 'good', icon: 'refresh' },
  running: { label: '运行中', tone: 'info', icon: 'activity' },
};

export function stepMeta(step, label) {
  const meta = ACTIVE_STEP_META[step] || { label: '运行中', tone: 'info', icon: 'activity' };
  return { ...meta, label: label || meta.label };
}

export function jobInput(job) {
  const expected = job?.expected || {};
  const markers = Array.isArray(expected.markers) ? expected.markers : [];
  const mustAbsent = Array.isArray(expected.must_absent) ? expected.must_absent : [];
  return {
    imagePath: job?.image || '',
    imageName: basename(job?.image),
    markers,
    mustAbsent,
    channels: Array.isArray(job?.channels) ? job.channels : [],
  };
}

export function detailTimer(seconds) {
  if (seconds === null || seconds === undefined) return '';
  return seconds < 0 ? '' : `+${fmtDuration(seconds)}`;
}

export function uniqueArtifacts(artifacts) {
  const files = new Map();
  for (const artifact of artifacts || []) {
    const key = typeof artifact === 'string' ? artifact : artifact.path || artifact.name;
    files.set(key, artifact);
  }
  return [...files.values()];
}
