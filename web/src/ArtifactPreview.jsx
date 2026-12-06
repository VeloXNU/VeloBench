import { memo, useEffect, useLayoutEffect, useRef, useState } from 'react';
import { Icon } from './icons.jsx';
import { humanSize } from './format.js';

// The archived-file API addresses 32 KiB chunks by zero-based page.
const CHUNK = 32 * 1024;
const LogText = memo(function LogText({ text }) {
  return text.split(/(\b(?:panic|fatal|error|failed|warn(?:ing)?)\b|\[\s*\d+\.\d+\])/gi).map((part, i) => {
    if (!(i % 2)) return part;
    const type = part.startsWith('[') ? 'stamp' : /^warn/i.test(part) ? 'warn' : 'error';
    return <span key={i} className={'log-' + type}>{part}</span>;
  });
});

export function ArtifactPreview({ file, onClose }) {
  const dialog = useRef(null);
  const viewport = useRef(null);
  const tailFirst = /\.(log|jsonl)$/i.test(file.name);
  const last = Math.max(0, Math.ceil((file.size || 0) / CHUNK) - 1);
  // Reserve space for unread text, within browsers' maximum scrollable height.
  const extent = Math.min(8000, 8000000 / (last + 1));
  const [center, setCenter] = useState(tailFirst ? last : 0);
  const [pages, setPages] = useState([]);
  const [wrap, setWrap] = useState(true);
  const [error, setError] = useState(false);
  const [attempt, setAttempt] = useState(0);
  const [busy, setBusy] = useState(true);
  const [position, setPosition] = useState(tailFirst ? '文件末尾' : '文件开头');
  const cache = useRef(new Map());
  const anchor = useRef(null);
  const first = pages[0]?.page ?? 0;
  const after = pages.length ? pages.at(-1).page + 1 : 0;

  // A location can be in rendered text or in either unread spacer.
  function location() {
    const box = viewport.current;
    const y = box.scrollTop;
    const top = box.querySelector('.log-before');
    const bottom = box.querySelector('.log-after');
    if (y <= 1) return { page: 0, edge: 'start' };
    if (box.scrollHeight - box.clientHeight - y <= 2) return { page: last, edge: 'end' };
    const inSpacer = y < top.offsetTop + top.offsetHeight
      ? (y - top.offsetTop) / extent
      : y >= bottom.offsetTop ? after + (y - bottom.offsetTop) / extent : null;
    if (inSpacer !== null) {
      const index = Math.max(0, Math.min(last, inSpacer));
      return { page: Math.floor(index), fraction: index % 1 };
    }
    const spans = [...box.querySelectorAll('[data-page]')];
    const el = spans.find(el => el.offsetTop + el.offsetHeight > y) ?? spans.at(-1);
    return { page: Number(el?.dataset.page ?? center), offset: y - (el?.offsetTop ?? 0) };
  }

  useLayoutEffect(() => {
    dialog.current.showModal();
    viewport.current.focus();
    if (tailFirst) viewport.current.scrollTop = viewport.current.scrollHeight;
  }, []);

  useEffect(() => {
    const controller = new AbortController();
    const start = Math.max(0, center - 1);
    const stop = Math.min(last, center + 1);
    async function read() {
      setBusy(true);
      setError(false);
      try {
        const window = await Promise.all(Array.from({ length: stop - start + 1 }, async (_, i) => {
          const page = start + i;
          if (cache.current.has(page)) return cache.current.get(page);
          const response = await fetch(file.url + '?page=' + page, { signal: controller.signal });
          if (!response.ok) throw new Error(String(response.status));
          return response.json();
        }));
        if (controller.signal.aborted) return;
        anchor.current = location();
        cache.current = new Map(window.map(p => [p.page, p]));
        setPages(window);
      } catch {
        if (!controller.signal.aborted) setError(true);
      } finally {
        if (!controller.signal.aborted) setBusy(false);
      }
    }
    read();
    return () => controller.abort();
  }, [center, attempt]);

  useLayoutEffect(() => {
    const pos = anchor.current;
    if (!pos) return;
    anchor.current = null;
    const box = viewport.current;
    const el = box.querySelector('[data-page="' + pos.page + '"]');
    if (pos.edge === 'end') box.scrollTop = box.scrollHeight;
    else if (pos.edge === 'start') box.scrollTop = 0;
    else if (el) box.scrollTop = el.offsetTop + (pos.offset ?? pos.fraction * el.offsetHeight);
    else if (pos.page < first) box.scrollTop = (pos.page + (pos.fraction || 0)) * extent;
    else box.scrollTop = box.querySelector('.log-after').offsetTop + (pos.page - after + (pos.fraction || 0)) * extent;
    scroll();
  }, [pages, wrap]);

  function scroll() {
    const box = viewport.current;
    const range = box.scrollHeight - box.clientHeight;
    const percent = Math.floor(100 * box.scrollTop / Math.max(1, range));
    setPosition(range <= 1 ? '全文' : box.scrollTop <= 1 ? '文件开头'
      : range - box.scrollTop <= 2 ? '文件末尾' : percent + '%');
    if (box.scrollHeight > box.clientHeight) setCenter(location().page);
  }

  function jump(end) {
    const box = viewport.current;
    box.scrollTop = end ? box.scrollHeight : 0;
    box.focus();
    scroll();
  }

  return (
    <dialog className="artifact-preview" ref={dialog} onClose={onClose} aria-label={file.name}
      onKeyDown={e => {
        if ((e.ctrlKey || e.metaKey) && ['Home', 'End'].includes(e.key)) {
          e.preventDefault();
          jump(e.key === 'End');
        }
      }}>
      <header className="log-head">
        <span className="log-icon"><Icon name="terminal" size={20} /></span>
        <div className="log-title"><strong>{file.name}</strong><small>{file.runTag} · {humanSize(file.size)}</small></div>
        <a className="log-tool" href={file.url} download={file.name} aria-label="下载原文件"><Icon name="download" />下载</a>
        <button className="log-tool" aria-label="关闭预览" onClick={() => dialog.current.close()}><Icon name="x" /></button>
      </header>
      <nav className="log-tools" aria-label="文件导航">
        <button onClick={() => jump(false)} title="Ctrl+Home">↑ 文件开头</button>
        <button className="log-tail" onClick={() => jump(true)} title="Ctrl+End">↓ 文件末尾</button>
        <button className="log-wrap" aria-pressed={wrap} onClick={() => { anchor.current = location(); setWrap(!wrap); }}>自动换行</button>
        <span className="log-position">{position}</span>
      </nav>
      <div className={'preview-text' + (wrap ? ' wrap' : '')} ref={viewport} onScroll={scroll} tabIndex={0} aria-label="文件内容">
        <div aria-hidden="true" className="log-before" style={{ height: first * extent }} />
        {pages.map(page => <span key={page.page} data-page={page.page}><LogText text={page.text} /></span>)}
        <div aria-hidden="true" className="log-after" style={{ height: (last + 1 - after) * extent }} />
      </div>
      {(busy || error || !file.size) && <div className="log-feedback" role="status">{error
        ? <button onClick={() => setAttempt(n => n + 1)}>读取失败 · 重试</button>
        : busy ? '读取中…' : '空文件'}</div>}
    </dialog>
  );
}
