import {readFileSync} from 'node:fs';
import {defineConfig} from 'vite';

const builtAt = new Date().toISOString();
const publicFiles = ['favicon.svg', 'third-party-notices.txt'];

export default defineConfig(({mode}) => {
  const pages = mode === 'github-pages';
  return {
    base: pages ? '/agere/' : '/site/',
    publicDir: pages ? false : 'public',
    build: {
      outDir: pages ? 'dist-pages' : '../../clinical_core/agere/site_dist',
      emptyOutDir: true,
    },
    plugins: [{
      name: 'agere-site-assets',
      generateBundle() {
        if (pages) {
          for (const fileName of publicFiles) {
            this.emitFile({
              type: 'asset',
              fileName,
              source: readFileSync(new URL('./public/' + fileName, import.meta.url)),
            });
          }
          this.emitFile({type: 'asset', fileName: '.nojekyll', source: ''});
          return;
        }
        this.emitFile({
          type: 'asset',
          fileName: 'build-meta.json',
          source: JSON.stringify({built_at: builtAt, timezone: 'America/Chicago', evidence_reviewed: '2026-10-18'}, null, 2),
        });
      },
    }],
  };
});
