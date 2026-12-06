import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { api } from './api.js';
import { fmtTime } from './format.js';
import { Icon } from './icons.jsx';
import { StateDot, ToastHost } from './ui.jsx';
import { StatusBar } from './StatusBar.jsx';
import { TaskList } from './TaskList.jsx';
import { TaskDetail } from './TaskDetail.jsx';
import { RunDetail } from './RunDetail.jsx';
import { DeviceInsight } from './DeviceInsight.jsx';
import { TopBar } from './TopBar.jsx';

function parseRoute(pathname = window.location.pathname) {
  const parts = String(pathname || '/').split('/').filter(Boolean);
  if (parts[0] === 'devices' && parts[1]) return { name: 'device', deviceId: decodeURIComponent(parts[1]) };
  if (parts[0] === 'runs' && parts[1]) return { name: 'run', tag: decodeURIComponent(parts[1]) };
  return { name: 'home' };
}

function defaultDeviceId(devices) {
  if (!devices || !devices.length) return null;
  const byState = (state) => devices.find((device) => (device.state_snapshot?.state || device.state) === state);
  const active = devices.find((device) => device.active?.job_id);
  const needsPhysical = byState('needs_physical');
  const online = devices.find((device) => device.state_snapshot?.state !== 'absent');
  return (active || needsPhysical || online || devices[0]).device_id;
}

export default function App() {
  const [route, setRoute] = useState(() => parseRoute());
  const [devices, setDevices] = useState(null);
  const [view, setView] = useState(null);
  const [runEntry, setRunEntry] = useState(undefined);
  const [runJob, setRunJob] = useState(null);
  const [currentId, setCurrentId] = useState(() => parseRoute().deviceId || null);
  const [selectedJobId, setSelectedJobId] = useState(
    () => new URLSearchParams(window.location.search).get('job') || null,
  );
  const [error, setError] = useState(null);
  const [loading, setLoading] = useState(true);
  const [refreshing, setRefreshing] = useState(false);
  const [lastRefresh, setLastRefresh] = useState(null);
  const [nowTick, setNowTick] = useState(() => Date.now());
  const [live, setLive] = useState(false);
  const [auto, setAuto] = useState(() => {
    try {
      return localStorage.getItem('plugbench.auto') !== '0';
    } catch {
      return true;
    }
  });

  const pending = useRef(null);
  const aliveRef = useRef(true);

  const navigate = useCallback((path) => {
    if (window.location.pathname !== path) window.history.pushState({}, '', path);
    setRoute(parseRoute(path));
  }, []);

  useEffect(() => {
    aliveRef.current = true;
    return () => {
      aliveRef.current = false;
    };
  }, []);

  useEffect(() => {
    const onPop = () => setRoute(parseRoute());
    window.addEventListener('popstate', onPop);
    return () => window.removeEventListener('popstate', onPop);
  }, []);

  const targetDevice = route.deviceId || currentId;
  // Refresh the sidebar independently. Moving between runs on the same device
  // must never start another queue download or block the selected run.
  const fetchAll = useCallback(async ({ silent = false } = {}) => {
    if (pending.current?.device === targetDevice && silent) return;
    const request = { device: targetDevice };
    pending.current = request;
    const valid = () => aliveRef.current && pending.current === request;
    if (!silent) setRefreshing(true);
    try {
      const deviceList = await api.devices();
      if (!valid()) return;
      setDevices(deviceList);
      const deviceId = targetDevice || defaultDeviceId(deviceList);
      if (deviceId) {
        setCurrentId(deviceId);
        if (!targetDevice) return; // the device effect now owns the fetch
        const data = await api.device(deviceId);
        if (!valid()) return;
        setView(data);
      } else {
        setView(null);
      }
      setLoading(false);
      setError(null);
      setLastRefresh(new Date());
    } catch (err) {
      if (valid()) {
        setError(err.message);
        setLoading(false);
      }
    } finally {
      if (valid()) setRefreshing(false);
      if (pending.current === request) pending.current = null;
    }
  }, [targetDevice]);

  useEffect(() => {
    if (view && view.device_id !== targetDevice) setView(null);
    fetchAll();
    return () => { pending.current = null; };
  }, [fetchAll]);

  const archiveCache = useRef(new Map());
  const runTag = route.tag;
  const listedRun = view?.queue?.jobs?.find(job => job.run_tag === runTag);
  useEffect(() => {
    if (!runTag) return;
    let current = true;
    const controller = new AbortController();
    const cached = archiveCache.current.get(runTag);
    if (cached) {
      setRunEntry(cached.entry);
      setRunJob(cached.job);
      setSelectedJobId(cached.entry.job_id);
      setCurrentId(cached.entry.device_id);
      return;
    }
    setRunEntry(undefined);
    setRunJob(null);
    async function load() {
      const payload = await api.runsForTag(runTag, controller.signal);
      if (!current) return;
      const entry = payload.runs?.[0] || null;
      setRunEntry(entry);
      if (!entry) return;
      setCurrentId(entry.device_id);
      setSelectedJobId(entry.job_id);
      const detail = entry.job_id ? await api.job(entry.device_id, entry.job_id, controller.signal) : null;
      if (!current) return;
      setRunJob(detail?.job || null);
      if (!entry.in_progress && detail?.job) {
        const cache = archiveCache.current;
        if (cache.size >= 32) cache.delete(cache.keys().next().value);
        cache.set(runTag, { entry, job: detail.job });
      }
    }
    load().catch(err => {
      if (current) { setError(err.message); setRunEntry(entry => entry ?? null); }
    });
    return () => { current = false; controller.abort(); };
  }, [runTag, listedRun?.status, listedRun?.updated_at]);

  // 1 s local clock: running/等待 durations tick every second between pushes.
  useEffect(() => {
    if (!auto) return undefined;
    const timer = window.setInterval(() => setNowTick(Date.now()), 1000);
    return () => window.clearInterval(timer);
  }, [auto]);

  // Server-Sent Events: backend pushes a 'change' tick on any state/queue change,
  // then we refetch the JSON API. 5 s polling below remains as fallback.
  useEffect(() => {
    if (!auto || typeof EventSource === 'undefined') {
      setLive(false);
      return undefined;
    }
    let source;
    try {
      source = new EventSource('/api/events');
    } catch {
      setLive(false);
      return undefined;
    }
    const onOpen = () => setLive(true);
    const onChange = () => {
      if (!document.hidden) fetchAll({ silent: true });
    };
    const onError = () => setLive(false); // EventSource reconnects automatically
    source.addEventListener('open', onOpen);
    source.addEventListener('change', onChange);
    source.addEventListener('error', onError);
    return () => {
      source.removeEventListener('open', onOpen);
      source.removeEventListener('change', onChange);
      source.removeEventListener('error', onError);
      source.close();
      setLive(false);
    };
  }, [auto, fetchAll]);

  // catch up immediately when the tab becomes visible again
  useEffect(() => {
    const onVisibility = () => {
      if (!document.hidden) fetchAll({ silent: true });
    };
    document.addEventListener('visibilitychange', onVisibility);
    return () => document.removeEventListener('visibilitychange', onVisibility);
  }, [fetchAll]);

  // 5 s incremental polling fallback (no page reload, no flicker)
  useEffect(() => {
    if (!auto || live) return undefined;
    const timer = window.setInterval(() => {
      if (!document.hidden) fetchAll({ silent: true });
    }, 5000);
    return () => window.clearInterval(timer);
  }, [auto, live, fetchAll]);

  // manual refresh shortcut
  useEffect(() => {
    const onKey = (event) => {
      if (event.ctrlKey || event.metaKey || event.altKey || event.shiftKey) return;
      const tagName = event.target?.tagName || '';
      if ((event.key === 'r' || event.key === 'R') && !/INPUT|TEXTAREA|SELECT/.test(tagName)) {
        event.preventDefault();
        fetchAll();
      }
    };
    window.addEventListener('keydown', onKey);
    return () => window.removeEventListener('keydown', onKey);
  }, [fetchAll]);

  // keep selection valid and sensible (only once the queue is actually loaded)
  useEffect(() => {
    if (route.name === 'run') return;
    if (!view) return;
    const jobs = view.queue?.jobs || [];
    if (!jobs.length) {
      if (selectedJobId !== null) setSelectedJobId(null);
      return;
    }
    if (selectedJobId && jobs.some((job) => job.id === selectedJobId)) return;
    const preferred = jobs.find((job) => job.status === 'running')
      || jobs.find((job) => job.status === 'pending')
      || jobs.find((job) => job.status === 'failed')
      || jobs[0];
    setSelectedJobId(preferred.id);
  }, [view, route.name, selectedJobId]);

  const toggleAuto = useCallback(() => {
    setAuto((value) => {
      const next = !value;
      try {
        localStorage.setItem('plugbench.auto', next ? '1' : '0');
      } catch {
        /* storage disabled */
      }
      return next;
    });
  }, []);

  const selectDevice = useCallback((deviceId) => navigate(`/devices/${encodeURIComponent(deviceId)}`), [navigate]);
  const openRun = useCallback((tag) => navigate(`/runs/${encodeURIComponent(tag)}`), [navigate]);
  const goHome = useCallback(() => {
    navigate('/');
  }, [navigate]);

  // Deep-linkable task selection: keep ?job=<id> in sync on the dashboard.
  const selectJob = useCallback((jobId) => {
    setSelectedJobId(jobId);
    if (!jobId || route.name === 'run') return;
    const url = new URL(window.location.href);
    url.searchParams.set('job', jobId);
    window.history.replaceState({}, '', `${url.pathname}${url.search}`);
  }, [route.name]);

  const jobs = view?.queue?.jobs || [];
  const summary = useMemo(() => jobs.find(job => job.id === selectedJobId), [jobs, selectedJobId]);
  const [detail, setDetail] = useState(null);
  const jobCache = useRef(new Map());
  const detailDevice = view?.device_id;
  useEffect(() => {
    if (route.name === 'run' || !detailDevice || !summary) return;
    const key = detailDevice + '/' + summary.id;
    const saved = jobCache.current.get(key);
    if (saved && saved.updated_at === summary.updated_at && saved.status === summary.status) {
      setDetail(saved);
      return;
    }
    const controller = new AbortController();
    api.job(detailDevice, summary.id, controller.signal)
      .then(({ job }) => {
        if (controller.signal.aborted) return;
        setDetail(job);
        if (!['running', 'pending'].includes(job.status)) {
          const cache = jobCache.current;
          if (cache.size >= 32) cache.delete(cache.keys().next().value);
          cache.set(key, job);
        }
      })
      .catch(err => { if (!controller.signal.aborted) setError(err.message); });
    return () => controller.abort();
  }, [route.name, detailDevice, summary?.id, summary?.updated_at, summary?.status]);
  const selectedJob = detail?.id === selectedJobId ? detail : (summary?.expected ? summary : null);

  useEffect(() => {
    if (route.name === 'run') {
      document.title = `run ${route.tag} · plugbench`;
    } else {
      document.title = `${currentId || 'plugbench'} · 任务 · plugbench`;
    }
  }, [route, currentId]);

  const detailView = route.name === 'run' ? (
    <RunDetail key={route.tag}
      entry={runEntry?.run_tag === route.tag ? runEntry : null}
      job={runJob?.run_tag === route.tag ? runJob : null}
      deviceId={runEntry?.device_id || currentId}
      loading={runEntry === undefined || Boolean(runEntry && runEntry.run_tag !== route.tag)}
      now={nowTick}
      onBackToDevice={() => {
        if (runEntry?.device_id) navigate(`/devices/${encodeURIComponent(runEntry.device_id)}`);
        else navigate('/');
      }}
    />
  ) : (
    <TaskDetail key={selectedJob?.id || 'empty'} job={selectedJob} loading={loading || Boolean(summary && !selectedJob)} onOpenRun={openRun} now={nowTick} active={view?.active} deviceId={view?.device_id || currentId} />
  );

  return (
    <div className={`app page-${route.name}`}>
      <TopBar
        devices={devices}
        currentId={currentId}
        onSelectDevice={selectDevice}
        lastRefresh={lastRefresh}
        refreshing={refreshing}
        auto={auto}
        live={live}
        onToggleAuto={toggleAuto}
        onRefresh={() => fetchAll()}
        onHome={goHome}
      />
      <StatusBar view={view} loading={loading} lastRefresh={lastRefresh} />
      {error ? (
        <div className="error-strip" role="alert">
          <Icon name="alert" size={13} />
          <span>无法获取数据：{error}</span>
          <button type="button" className="tbtn tiny" onClick={() => fetchAll()}>
            <Icon name="refresh" size={11} />
            <span>重试</span>
          </button>
        </div>
      ) : null}
      <main className="workspace">
        <TaskList
          jobs={jobs}
          selectedJobId={selectedJobId}
          runTag={route.name === 'run' ? route.tag : null}
          onSelect={(jobId) => {
            selectJob(jobId);
            if (route.name === 'run') {
              const job = jobs.find((item) => item.id === jobId);
              const target = job?.run_tag || null;
              if (target) navigate(`/runs/${encodeURIComponent(target)}`);
              else if (currentId) navigate(`/devices/${encodeURIComponent(currentId)}`);
            }
          }}
          loading={loading}
          now={nowTick}
        />
        <section className="detail-wrap" aria-label="任务详情">
          <div className="detail-stack">
            {!view && !loading && devices && devices.length === 0 ? (
              <div className="detail-pane">
                <div className="empty-row"><StateDot state="absent" /><span>暂无设备：服务没有发现 devices/*/adapter.py 适配器</span></div>
              </div>
            ) : (
              detailView
            )}
            {view ? <DeviceInsight view={view} onOpenRun={openRun} /> : null}
          </div>
        </section>
      </main>
      <ToastHost />
    </div>
  );
}

// Exported for quick smoke checks in dev console.
export { parseRoute, defaultDeviceId };
