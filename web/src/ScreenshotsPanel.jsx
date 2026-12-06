import { useCallback, useEffect, useState } from 'react';
import { createPortal } from 'react-dom';
import { api } from './api.js';
import { fmtTime, humanSize } from './format.js';
import { Icon } from './icons.jsx';

export function ScreenshotsPanel({ deviceId, runTag }) {
  const [items, setItems] = useState([]);
  const [loading, setLoading] = useState(true);
  const [failed, setFailed] = useState(false);
  const [openIndex, setOpenIndex] = useState(-1);

  const load = useCallback(async () => {
    if (!deviceId || !runTag) {
      setItems([]);
      setLoading(false);
      return;
    }
    try {
      const data = await api.screenshots(deviceId, runTag);
      setItems(Array.isArray(data.screenshots) ? data.screenshots : []);
      setFailed(false);
    } catch {
      setItems([]);
      setFailed(true);
    } finally {
      setLoading(false);
    }
  }, [deviceId, runTag]);

  useEffect(() => {
    setLoading(true);
    load();
  }, [load]);

  useEffect(() => {
    const timer = window.setInterval(() => {
      if (!document.hidden) load();
    }, 5000);
    return () => window.clearInterval(timer);
  }, [load]);

  useEffect(() => {
    if (openIndex < 0) return undefined;
    const onKey = (event) => {
      if (event.key === 'Escape') setOpenIndex(-1);
      else if (event.key === 'ArrowRight') {
        setOpenIndex((index) => Math.min(items.length - 1, index + 1));
      } else if (event.key === 'ArrowLeft') {
        setOpenIndex((index) => Math.max(0, index - 1));
      }
    };
    window.addEventListener('keydown', onKey);
    const previousOverflow = document.body.style.overflow;
    document.body.style.overflow = 'hidden';
    return () => {
      window.removeEventListener('keydown', onKey);
      document.body.style.overflow = previousOverflow;
    };
  }, [openIndex, items.length]);

  useEffect(() => {
    if (openIndex >= items.length) setOpenIndex(-1);
  }, [items.length, openIndex]);

  if (!runTag) return <div className="camera-empty">本轮无 USB 无损截屏</div>;
  if (loading && !items.length) {
    return (
      <div className="camera-empty"><span className="spinner tiny" /> 加载 USB 无损截屏…</div>
    );
  }
  if (!items.length) {
    return (
      <div className="camera-empty">
        {failed ? 'USB 无损截屏接口不可用' : '本轮无 USB 无损截屏'}
      </div>
    );
  }

  const current = openIndex >= 0 ? items[openIndex] : null;

  return (
    <>
      <div className="camera-section">
        <div className="camera-meta">
          <span className="camera-count"><Icon name="phone" size={13} /><b>{items.length}</b> 张无损截屏</span>
          <span className="muted small">点击缩略图看原图</span>
          {loading ? <span className="spinner tiny" aria-label="刷新中" /> : null}
        </div>
        <div className="screenshot-strip" role="list" aria-label="USB 无损截屏">
          {items.map((item, index) => (
            <button
              key={item.file}
              type="button"
              role="listitem"
              className="screenshot-thumb"
              onClick={() => setOpenIndex(index)}
              title={`${item.file} · ${humanSize(item.bytes)} · ${fmtTime(item.mtime, { date: true, seconds: true })}`}
            >
              <img src={item.url} alt={item.file} loading="lazy" decoding="async" />
              <span className="screenshot-thumb-label">{item.file} · {humanSize(item.bytes)}</span>
            </button>
          ))}
        </div>
      </div>
      {current ? createPortal(
        <div
          className="lightbox"
          role="dialog"
          aria-modal="true"
          aria-label="USB 无损截屏预览"
          onClick={() => setOpenIndex(-1)}
        >
          <div className="lightbox-stage" onClick={(event) => event.stopPropagation()}>
            <img className="lightbox-img" src={current.url} alt={current.file} />
            <div className="lightbox-bar">
              <span className="lightbox-time">{current.file}</span>
              <span className="muted">{humanSize(current.bytes)}</span>
              <span className="muted">{fmtTime(current.mtime, { date: true, seconds: true })}</span>
              <span className="lightbox-count">{openIndex + 1} / {items.length}</span>
              <span className="spacer" />
              <a className="tbtn" href={current.url} target="_blank" rel="noreferrer">
                <Icon name="download" size={12} /><span>打开原图</span>
              </a>
              <button
                type="button"
                className="tbtn"
                onClick={() => setOpenIndex((index) => Math.max(0, index - 1))}
                disabled={openIndex <= 0}
                title="上一张（←）"
              >
                <Icon name="arrow-left" size={12} /><span>上一张</span>
              </button>
              <button
                type="button"
                className="tbtn"
                onClick={() => setOpenIndex((index) => Math.min(items.length - 1, index + 1))}
                disabled={openIndex >= items.length - 1}
                title="下一张（→）"
              >
                <span>下一张</span><Icon name="arrow-right" size={12} />
              </button>
              <button type="button" className="tbtn" onClick={() => setOpenIndex(-1)} title="关闭（Esc）">
                <Icon name="x" size={12} /><span>关闭</span>
              </button>
            </div>
          </div>
        </div>,
        document.body,
      ) : null}
    </>
  );
}
