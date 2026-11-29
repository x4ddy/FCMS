import { writeFile } from 'node:fs/promises'
import { build } from 'vite'

const origin = process.env.VITE_FAMILYCART_API_ORIGIN?.trim()
const backend = origin && URL.canParse(origin) ? new URL(origin) : null

if (!backend || backend.protocol !== 'https:' || backend.username || backend.password ||
    backend.pathname !== '/' || backend.search || backend.hash) {
  throw new Error('Set VITE_FAMILYCART_API_ORIGIN to the HTTPS origin of the Render web service.')
}

const outputDirectory = '.vercel/output'
const apiPath = '^/api(?:/(.*))?$'

process.env.VITE_FAMILYCART_API_ORIGIN = backend.origin
await build({ build: { outDir: `${outputDirectory}/static`, emptyOutDir: true } })

// Generate the proxy route during the build, when the project environment is available.
const config = {
  version: 3,
  routes: [
    { src: apiPath, headers: { 'x-vercel-enable-rewrite-caching': '0' }, continue: true },
    { handle: 'filesystem' },
    { src: apiPath, dest: `${backend.origin}/api/$1`, check: true },
    { src: '^/orders(?:/.*)?$', dest: '/index.html', check: true },
  ],
}

await writeFile(`${outputDirectory}/config.json`, `${JSON.stringify(config, null, 2)}\n`)
