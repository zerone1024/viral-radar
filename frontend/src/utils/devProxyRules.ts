export function createDevProxyRules(target = 'http://127.0.0.1:8000') {
  return {
    '^/api(?:/|\\?|$)': {
      target,
      changeOrigin: true,
    },
    '^/docs(?:/|\\?|$)': {
      target,
      changeOrigin: true,
    },
  }
}
