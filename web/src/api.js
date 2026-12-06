// Small JSON API client — the frontend only talks to /api/*, never to HTML.
async function getJSON(path, signal, priority = 'auto') {
  const response = await fetch(path, {
    headers: { Accept: 'application/json' },
    cache: 'no-store',
    signal,
    priority,
  });
  if (!response.ok) {
    let detail = '';
    try {
      const body = await response.json();
      detail = body && body.error ? ` · ${body.error}` : '';
    } catch {
      /* non-JSON error body */
    }
    throw new Error(`${response.status} ${response.statusText}${detail}`);
  }
  return response.json();
}

// A rolling deployment can publish the same read-only projection while the
// existing HTTP process is still serving active bench clients.
async function deviceView(id) {
  const snapshot = document.querySelector('meta[name="plugbench-list-snapshot"]');
  if (snapshot && typeof DecompressionStream !== 'undefined') {
    try {
      const url = snapshot.content + encodeURIComponent(id) + '.json.gz';
      const response = await fetch(url, {cache: 'no-store'});
      if (response.ok) {
        const stream = response.body.pipeThrough(new DecompressionStream('gzip'));
        const { written_at, view } = await new Response(stream).json();
        const age = Date.parse(response.headers.get('Date')) - written_at;
        if (age >= -1000 && age < 15000 && view.device_id === id) return view;
      }
    } catch { /* The publisher may have handed over to the live endpoint. */ }
  }
  return getJSON(`/api/devices/${encodeURIComponent(id)}?view=list`);
}

export const api = {
  devices: () => getJSON('/api/devices?view=list'),
  device: deviceView,
  job: (id, job, signal) => getJSON(`/api/devices/${encodeURIComponent(id)}/queue/${encodeURIComponent(job)}`, signal, 'high'),
  runsForTag: (tag, signal) => getJSON(`/api/runs?tag=${encodeURIComponent(tag)}`, signal, 'high'),
  runsForDevice: (id) => getJSON(`/api/runs?device=${encodeURIComponent(id)}`),
  camera: (id, tag) =>
    getJSON(`/api/devices/${encodeURIComponent(id)}/runs/${encodeURIComponent(tag)}/camera`),
  screenshots: (id, tag) =>
    getJSON(`/api/devices/${encodeURIComponent(id)}/runs/${encodeURIComponent(tag)}/screenshots`),
};
