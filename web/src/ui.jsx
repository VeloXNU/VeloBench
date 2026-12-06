import { useEffect, useRef, useState } from 'react';
import { Icon } from './icons.jsx';
import {
  eventText,
  priorityMeta,
  stateMeta,
  statusMeta,
  verdictMeta,
} from './format.js';

// ------------------------------------------------------------------- toasts
const toastListeners = new Set();

export function toast(message) {
  toastListeners.forEach((listener) => listener(message));
}

export function ToastHost() {
  const [message, setMessage] = useState(null);
  const timer = useRef(null);
  useEffect(() => {
    const listener = (text) => {
      setMessage(text);
      window.clearTimeout(timer.current);
      timer.current = window.setTimeout(() => setMessage(null), 1800);
    };
    toastListeners.add(listener);
    return () => {
      toastListeners.delete(listener);
      window.clearTimeout(timer.current);
    };
  }, []);
  return (
    <div className={`toast${message ? ' show' : ''}`} role="status" aria-live="polite">
      {message || ''}
    </div>
  );
}

// ------------------------------------------------------------------- badges
export function Badge({ tone = 'idle', icon, className = '', title, children }) {
  return (
    <span className={`badge tone-${tone}${className ? ` ${className}` : ''}`} title={title}>
      {icon ? <Icon name={icon} size={12} className="badge-ic" /> : null}
      <span>{children}</span>
    </span>
  );
}

export function StateBadge({ state, big = false, showZh = true }) {
  const meta = stateMeta(state);
  return (
    <span className={`badge state tone-${meta.tone}${big ? ' badge-lg' : ''}`}>
      <Icon name="dot" size={big ? 10 : 8} className="state-dot-ic" />
      <b>{meta.code}</b>
      {showZh && meta.zh && meta.zh !== meta.code ? <span className="badge-zh">{meta.zh}</span> : null}
    </span>
  );
}

export function StatusBadge({ status, compact = false }) {
  const meta = statusMeta(status);
  return (
    <span className={`badge status tone-${meta.tone}${compact ? ' badge-compact' : ''}`} title={meta.zh}>
      <Icon name={meta.icon || 'dot'} size={meta.icon ? 12 : 7} className="state-dot-ic" />
      <span>{compact ? (meta.short || meta.code) : meta.zh || meta.code}</span>
    </span>
  );
}

export function VerdictBadge({ verdict, big = false, compact = false }) {
  const meta = verdictMeta(verdict);
  if (!meta) {
    return <span className="badge tone-idle badge-compact verdict-none">—</span>;
  }
  const label = meta.zh || meta.code;
  return (
    <span title={meta.code} className={`badge verdict tone-${meta.tone}${big ? ' badge-lg' : ''}${compact ? ' badge-compact' : ''}`}>
      <b>{label}</b>
    </span>
  );
}

export function PriorityBadge({ priority, band, compact = false }) {
  const meta = priorityMeta(priority, band);
  return (
    <span className={`badge prio tone-${meta.tone}${compact ? ' badge-compact' : ''}`} title={`priority ${priority} · ${meta.zh}`}>
      <b>{meta.code}</b>
      {!compact ? <span className="badge-zh">{meta.zh}</span> : null}
    </span>
  );
}

export function LineBadge({ line }) {
  const text = String(line || '?').toUpperCase();
  const tone = text === 'A' ? 'warn' : text === 'B' ? 'info' : 'idle';
  return <span className={`badge line tone-${tone}`}>{text}</span>;
}

// --------------------------------------------------------------------- copy
export async function copyText(value) {
  const text = value === null || value === undefined ? '' : String(value);
  if (navigator.clipboard && window.isSecureContext) {
    await navigator.clipboard.writeText(text);
    return true;
  }
  const area = document.createElement('textarea');
  area.value = text;
  area.setAttribute('readonly', '');
  area.style.position = 'fixed';
  area.style.opacity = '0';
  document.body.appendChild(area);
  area.select();
  const ok = document.execCommand('copy');
  document.body.removeChild(area);
  return ok;
}

export function CopyButton({ value, label, iconOnly = true, className = '', title }) {
  const [copied, setCopied] = useState(false);
  const timer = useRef(null);
  useEffect(() => () => window.clearTimeout(timer.current), []);
  const onClick = async (event) => {
    event.preventDefault();
    event.stopPropagation();
    try {
      await copyText(value);
      setCopied(true);
      toast(`已复制 ${value}`);
      window.clearTimeout(timer.current);
      timer.current = window.setTimeout(() => setCopied(false), 1200);
    } catch {
      toast('复制失败，请手动选择');
    }
  };
  return (
    <button
      type="button"
      className={`copy-btn${className ? ` ${className}` : ''}`}
      onClick={onClick}
      title={title || `复制 ${value}`}
      aria-label={title || `复制 ${value}`}
    >
      <Icon name={copied ? 'check' : 'copy'} size={12} />
      {iconOnly ? null : <span>{copied ? '已复制' : (label || '复制')}</span>}
    </button>
  );
}

// --------------------------------------------------------------------- misc
export function Empty({ icon = 'dot', children, className = '' }) {
  return (
    <div className={`empty-row${className ? ` ${className}` : ''}`}>
      <Icon name={icon} size={15} />
      <span>{children}</span>
    </div>
  );
}

export function Spinner({ label = '加载中…' }) {
  return (
    <div className="boot-row" role="status">
      <span className="spinner" aria-hidden="true" />
      <span>{label}</span>
    </div>
  );
}

export function StateDot({ state, size = 8 }) {
  const meta = stateMeta(state);
  return <span className={`state-dot tone-${meta.tone}`} style={{ width: size, height: size }} aria-hidden="true" />;
}

export function EventInline({ value }) {
  return <span className="mono">{eventText(value)}</span>;
}

export function KV({ label, children, wide = false, mono = false }) {
  return (
    <div className={`kv${wide ? ' kv-wide' : ''}`}>
      <span className="kv-key">{label}</span>
      <span className={`kv-value${mono ? ' mono' : ''}`}>{children}</span>
    </div>
  );
}
