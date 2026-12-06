import { useEffect, useMemo, useRef, useState } from 'react';
import { Icon } from './icons.jsx';
import { fmtTime, stateMeta } from './format.js';
import { StateDot } from './ui.jsx';

function fleetSummary(devices) {
  const rows = devices || [];
  let online = 0;
  let active = 0;
  let pending = 0;
  for (const device of rows) {
    const meta = stateMeta(device.state_snapshot?.state || device.state);
    if (meta.online) online += 1;
    if (device.active?.job_id) active += 1;
    pending += Number(device.stats?.pending || 0);
  }
  return { total: rows.length, online, active, pending };
}

export function DeviceSelector({ devices, currentId, onSelect }) {
  const [open, setOpen] = useState(false);
  const [query, setQuery] = useState('');
  const rootRef = useRef(null);
  const searchRef = useRef(null);
  const list = devices || [];
  const current = list.find((device) => device.device_id === currentId);
  const meta = stateMeta(current?.state_snapshot?.state || current?.state);
  const fleet = useMemo(() => fleetSummary(list), [list]);

  useEffect(() => {
    if (!open) return undefined;
    const onPointerDown = (event) => {
      if (rootRef.current && !rootRef.current.contains(event.target)) setOpen(false);
    };
    const onKey = (event) => {
      if (event.key === 'Escape') setOpen(false);
    };
    document.addEventListener('mousedown', onPointerDown);
    document.addEventListener('keydown', onKey);
    const focusTimer = window.setTimeout(() => searchRef.current?.focus(), 0);
    return () => {
      document.removeEventListener('mousedown', onPointerDown);
      document.removeEventListener('keydown', onKey);
      window.clearTimeout(focusTimer);
    };
  }, [open]);

  const filtered = useMemo(() => {
    const needle = query.trim().toLowerCase();
    const rows = [...list].sort((a, b) => {
      const rank = (device) => {
        const state = device.state_snapshot?.state || device.state;
        if (state === 'needs_physical') return 0;
        if (state === 'edl_stuck') return 1;
        if (device.active?.job_id) return 2;
        if (state === 'absent') return 5;
        return 3;
      };
      return rank(a) - rank(b) || String(a.device_id).localeCompare(String(b.device_id));
    });
    if (!needle) return rows;
    return rows.filter((device) => {
      const blob = `${device.device_id} ${device.serial || ''} ${device.vidpid || ''}
        ${device.usb_state || ''} ${device.state_snapshot?.state || ''}`.toLowerCase();
      return blob.includes(needle);
    });
  }, [list, query]);

  const choose = (deviceId) => {
    setOpen(false);
    setQuery('');
    onSelect(deviceId);
  };

  return (
    <div className="device-select" ref={rootRef}>
      <button
        type="button"
        className="device-select-btn"
        onClick={() => setOpen((value) => !value)}
        aria-haspopup="listbox"
        aria-expanded={open}
        title="切换设备"
      >
        <StateDot state={current?.state_snapshot?.state || current?.state} size={9} />
        <span className="device-select-name mono">{current ? current.device_id : (currentId || '选择设备')}</span>
        {current ? <span className={`device-select-state tone-${meta.tone}`}>{meta.code}</span> : null}
        <Icon name="chevron" size={14} className={`chevron${open ? ' is-open' : ''}`} />
      </button>

      {open ? (
        <div className="device-menu" role="listbox" aria-label="设备列表">
          <div className="device-menu-head">
            <b>设备</b>
            <span className="muted">
              {fleet.total} 台 · {fleet.online} 在线 · {fleet.active} 活跃 · {fleet.pending} 待运行
            </span>
          </div>
          <label className="device-search">
            <Icon name="search" size={13} />
            <input
              ref={searchRef}
              value={query}
              onChange={(event) => setQuery(event.target.value)}
              placeholder="搜索 device / serial / vidpid"
              aria-label="搜索设备"
            />
          </label>
          <div className="device-menu-list">
            {filtered.map((device) => {
              const deviceState = device.state_snapshot?.state || device.state;
              const deviceMeta = stateMeta(deviceState);
              const stats = device.stats || {};
              return (
                <button
                  key={device.device_id}
                  type="button"
                  role="option"
                  aria-selected={device.device_id === currentId}
                  className={`device-option${device.device_id === currentId ? ' is-current' : ''}`}
                  onClick={() => choose(device.device_id)}
                >
                  <StateDot state={deviceState} size={9} />
                  <span className="device-option-main">
                    <b className="mono">{device.device_id}</b>
                    <small>
                      {device.serial || 'serial —'} · {device.vidpid || 'vidpid —'}
                    </small>
                  </span>
                  <span className="device-option-side">
                    {device.active?.job_id ? <span className="badge tone-info">活跃</span> : null}
                    <span className={`device-option-state tone-${deviceMeta.tone}`}>{deviceMeta.code}</span>
                    <span className="muted small">{stats.pending || 0} 待 · {stats.running || 0} 跑</span>
                  </span>
                </button>
              );
            })}
            {filtered.length === 0 ? <div className="device-menu-empty">没有匹配的设备</div> : null}
          </div>
        </div>
      ) : null}
    </div>
  );
}

export function TopBar({
  devices,
  currentId,
  onSelectDevice,
  lastRefresh,
  refreshing,
  auto,
  live = false,
  onToggleAuto,
  onRefresh,
  onHome,
}) {
  return (
    <header className="topbar">
      <div className="topbar-left">
        <a
          className="brand"
          href="/"
          title="plugbench 首页"
          onClick={(event) => {
            event.preventDefault();
            onHome();
          }}
        >
          <span className="brand-mark">
            <Icon name="activity" size={18} />
          </span>
          <span className="brand-text">
            <b>plugbench</b>
            <small>通用单轮测试台</small>
          </span>
        </a>
        <span
          className="refresh-info"
          title={live ? '实时推送已连接：设备状态/队列变化会立即刷新' : '轮询刷新：每 5 秒'}
        >
          <span className={`live-dot${live ? ' is-live' : ''}`} aria-hidden="true" />
          <Icon name="clock" size={12} />
          <span>更新于</span>
          <b>{lastRefresh ? fmtTime(lastRefresh, { seconds: true }) : '—'}</b>
          {refreshing ? <span className="spinner tiny" aria-label="刷新中" /> : null}
        </span>
        <button
          type="button"
          className={`tbtn${auto ? '' : ' is-off'}`}
          onClick={onToggleAuto}
          aria-pressed={auto}
          title={auto ? '每 5 秒自动刷新，点击暂停' : '自动刷新已暂停，点击恢复'}
        >
          <Icon name={auto ? 'pause' : 'play'} size={12} />
          <span>{auto ? '自动 5s' : '已暂停'}</span>
        </button>
        <button type="button" className="tbtn" onClick={onRefresh} title="立即刷新（快捷键 R）">
          <Icon name="refresh" size={12} />
          <span>刷新</span>
        </button>
      </div>
      <div className="topbar-right">
        <DeviceSelector devices={devices} currentId={currentId} onSelect={onSelectDevice} />
      </div>
    </header>
  );
}
