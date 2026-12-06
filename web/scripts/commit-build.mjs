// Copy the Vite build into the served locations (run by `npm run build`).
import { cp, mkdir, readFile, rm, writeFile } from 'node:fs/promises';
import { dirname, join, resolve } from 'node:path';
import { fileURLToPath } from 'node:url';

const web = resolve(dirname(fileURLToPath(import.meta.url)), '..');
const dist = join(web, 'dist');
const templates = join(web, 'templates');
const staticDir = join(web, 'static');

await mkdir(templates, { recursive: true });

// 1. static shell (Vite rewrote asset urls to /static/assets/<hashed>)
const html = await readFile(join(dist, 'index.html'), 'utf8');
await writeFile(join(templates, 'index.html'), html, 'utf8');

// 2. hashed js/css assets
await rm(join(staticDir, 'assets'), { recursive: true, force: true });
await cp(join(dist, 'assets'), join(staticDir, 'assets'), { recursive: true });

// 3. drop assets from the pre-Vite iteration so nothing stale is served
for (const legacy of ['plugbench.css', 'app.js',
  'react.production.min.js', 'react-dom.production.min.js']) {
  await rm(join(staticDir, legacy), { force: true });
}

console.log('commit-build: templates/index.html + static/assets committed');
