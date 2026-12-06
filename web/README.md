# plugbench web console

React SPA for the plugbench test bench. The UI is **frontend/backend separated**:
`core/service.py` only exposes JSON under `/api/*`, and this app renders it in the
browser. `web/render.py` returns the same static shell for `/`, `/devices/<id>`
and `/runs/<tag>`; the app routes on `location.pathname`.

## Layout

```
web/
  index.html            Vite entry (source, dev only)
  vite.config.mjs       base=/static/, dev proxy to :8770
  package.json          React + Vite build; runtime never needs node
  src/
    main.jsx            React bootstrap (StrictMode + createRoot)
    App.jsx             routing, 5s polling, layout
    TopBar.jsx          title / refresh time / right-top device selector
    StatusBar.jsx       always-visible device state + queue counters
    TaskList.jsx        compact task table (left, 336px)
    TaskDetail.jsx      Input / Process / Output / Artifacts blocks
    RunDetail.jsx       archived run page (verdict, summary, phases, artifacts)
    DeviceInsight.jsx   bottom strip: device state events + recent runs
    api.js              JSON API client (no HTML scraping)
    format.js           pure formatting + status/verdict colour mapping
    ui.jsx              badges, copy button, toast, empty states
    icons.jsx           inline SVG icon set
    styles.css          design tokens + layout (dark default, light prefers)
  scripts/commit-build.mjs  copies dist -> templates/index.html + static/assets/
  templates/index.html      built SPA shell served by web/render.py (committed)
  static/assets/*           built JS/CSS (committed)
```

## Build (needs Node 18+, never needed at runtime)

```bash
cd web
npm install
npm run build
```

`npm run build` writes hashed bundles to `web/static/assets/` and the shell to
`web/templates/index.html`; commit both. The Python service serves them with the
right MIME types (see `core/service.py` static branch).

## Local dev

```bash
cd web && npm run dev      # http://localhost:5173, /api proxied to 127.0.0.1:8770
```

The production service must be restarted once after a backend/static change:
`sudo systemctl restart plugbench`.
