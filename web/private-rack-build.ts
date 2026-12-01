import { createHash } from 'node:crypto'
import type { Plugin } from 'vite'

// An opaque sandbox cannot fetch module scripts as the page's HTTPS origin. Give it the
// installed build in one document so no API or asset needs to grant the "null" origin access.
export function privateRackDocument(): Plugin {
  return {
    name: 'private-rack-document',
    generateBundle(_options, bundle) {
      const entry = Object.values(bundle).find(file => file.type === 'chunk' && file.isEntry)
      if (!entry || entry.type !== 'chunk' || entry.imports.length || entry.dynamicImports.length) {
        this.error('The isolated rack needs a self-contained web entry.')
      }
      const script = entry.code.replace(/<\/script/gi, '<\\/script')
      const hash = createHash('sha256').update(script).digest('base64')
      const css = Object.values(bundle).filter(file => file.type === 'asset' && file.fileName.endsWith('.css'))
        .map(file => file.type === 'asset' ? file.source.toString() : '').join('\n')
      this.emitFile({ type: 'asset', fileName: 'private-rack.html', source:
        `<!doctype html><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">` +
        `<meta http-equiv="Content-Security-Policy" content="script-src 'sha256-${hash}'">` +
        `<style>${css.replace(/<\/style/gi, '<\\/style')}</style><div id="root"></div><script type="module">${script}</script>`,
      })
    },
  }
}
