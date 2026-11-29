const configuredOrigin = process.env.VITE_FAMILYCART_API_ORIGIN?.trim()
const backend = configuredOrigin && URL.canParse(configuredOrigin) ? new URL(configuredOrigin) : null

if (!backend || backend.protocol !== 'https:' || backend.username || backend.password ||
    backend.pathname !== '/' || backend.search || backend.hash) {
  throw new Error('Set VITE_FAMILYCART_API_ORIGIN to the HTTPS origin of the Render web service.')
}

export const config = {
  framework: 'vite',
  buildCommand: 'npm run build',
  outputDirectory: 'dist',
  rewrites: [
    { source: '/api/:path*', destination: `${backend.origin}/api/:path*` },
    { source: '/orders/:path*', destination: '/index.html' },
  ],
  headers: [
    {
      source: '/api/:path*',
      headers: [{ key: 'x-vercel-enable-rewrite-caching', value: '0' }],
    },
  ],
}
