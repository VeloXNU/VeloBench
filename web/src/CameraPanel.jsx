import { useCallback, useEffect, useState } from 'react';
import { createPortal } from 'react-dom';
import { api } from './api.js';
import { fmtDuration } from './format.js';
import { Icon } from './icons.jsx';

function pad(number) {
  return String(number).padStart(2, '0');
}

function frameTime(at) {
  if (!at && at !== 0) return '—';
  const date = new Date(Number(at));
  if (Number.isNaN(date.getTime())) return '—';
  return `${pad(date.getHours())}:${pad(date.getMinutes())}:${pad(date.getSeconds())}`;
}

function frameDateTime(at) {
  if (!at && at !== 0) return '—';
  const date = new Date(Number(at));
  if (Number.isNaN(date.getTime())) return '—';
  return `${date.getFullYear()}-${pad(date.getMonth() + 1)}-${pad(date.getDate())} ` +
    `${pad(date.getHours())}:${pad(date.getMinutes())}:${pad(date.getSeconds())}`;
}

export function CameraPanel({ deviceId, runTag }) {
  const [frames, setFrames] = useState([]);
  const [loading, setLoading] = useState(true);
  const [failed, setFailed] = useState(false);
  const [openIndex, setOpenIndex] = useState(-1);

  const load = useCallback(async () => {
    if (!deviceId || !runTag) {
      setFrames([]);
      setLoading(false);
      return;
    }
    try {
      const data = await api.camera(deviceId, runTag);
      setFrames(Array.isArray(data.frames) ? data.frames : []);
      setFailed(false);
    } catch {
      setFrames([]);
      setFailed(true);
    } finally {
      setLoading(false);
    }
  }, [deviceId, runTag]);

  useEffect(() => {
    setLoading(true);
    load();
  }, [load]);

  // camera_worker captures every 2 s; refresh the strip while the detail is open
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
        setOpenIndex((index) => Math.min(frames.length - 1, index + 1));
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
  }, [openIndex, frames.length]);

  useEffect(() => {
    if (openIndex >= frames.length) setOpenIndex(-1);
  }, [frames.length, openIndex]);

  if (!runTag) return <div className="camera-empty">本轮无摄像头帧</div>;
  if (loading && !frames.length) {
    return (
      <div className="camera-empty"><span className="spinner tiny" /> 加载摄像头帧…</div>
    );
  }
  if (!frames.length) {
    return (
      <div className="camera-empty">
        {failed ? '摄像头帧不可用' : '本轮无摄像头帧'}
      </div>
    );
  }

  const first = frames[0];
  const last = frames[frames.length - 1];
  const span = Math.max(0, (Number(last.at || 0) - Number(first.at || 0)) / 1000);
  const snapshotRoot = document.querySelector('meta[name="plugbench-list-snapshot"]')?.content;
  const current = openIndex >= 0 ? frames[openIndex] : null;

  return (
    <>
      <div className="camera-section">
        <div className="camera-meta">
          <span className="camera-count"><Icon name="camera" size={13} /><b>{frames.length}</b> 帧</span>
          <span className="muted">跨度 {fmtDuration(span)}</span>
          <span className="muted small">点击缩略图预览</span>
          {loading ? <span className="spinner tiny" aria-label="刷新中" /> : null}
        </div>
        <div className="camera-strip" role="list" aria-label="摄像头帧">
          {frames.map((frame, index) => (
            <button
              key={frame.file}
              type="button"
              role="listitem"
              className="camera-thumb"
              onClick={() => setOpenIndex(index)}
              title={`${frameDateTime(frame.at)} · 第 ${index + 1} 帧`}
            >
              <img src={snapshotRoot ? snapshotRoot + 'thumbs/' + frame.url.slice('/camera/'.length) : frame.url + '?thumbnail=1'}
                   onError={event => {
                     const img = event.currentTarget;
                     if (snapshotRoot && !img.src.endsWith('?thumbnail=1')) img.src = frame.url + '?thumbnail=1';
                   }}
                   decoding="async" fetchpriority="low" alt={`摄像头帧 ${index + 1}`} loading="lazy" />
              <span className="camera-thumb-time">{frameTime(frame.at)}</span>
            </button>
          ))}
        </div>
      </div>
      {current ? createPortal(
        <div
          className="lightbox"
          role="dialog"
          aria-modal="true"
          aria-label="摄像头帧预览"
          onClick={() => setOpenIndex(-1)}
        >
          <div className="lightbox-stage" onClick={(event) => event.stopPropagation()}>
            <img className="lightbox-img" src={current.url} alt={`摄像头帧 ${openIndex + 1}`} />
            <div className="lightbox-bar">
              <span className="lightbox-time">{frameDateTime(current.at)}</span>
              <span className="lightbox-count">{openIndex + 1} / {frames.length}</span>
              <span className="spacer" />
              <button
                type="button"
                className="tbtn"
                onClick={() => setOpenIndex((index) => Math.max(0, index - 1))}
                disabled={openIndex <= 0}
                title="上一帧（←）"
              >
                <Icon name="arrow-left" size={12} /><span>上一张</span>
              </button>
              <button
                type="button"
                className="tbtn"
                onClick={() => setOpenIndex((index) => Math.min(frames.length - 1, index + 1))}
                disabled={openIndex >= frames.length - 1}
                title="下一帧（→）"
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
