// Builds the standalone site: the page plus its own copies of the two engines.
import { copyFile, mkdir } from 'node:fs/promises';

await mkdir('dist/lib', { recursive: true });
await copyFile('index.html', 'dist/index.html');
await copyFile('node_modules/three/build/three.module.min.js', 'dist/lib/three.js');
await copyFile('node_modules/@dimforge/rapier3d-compat/rapier.es.js', 'dist/lib/rapier.js');
