import { createApp } from 'vue'
import { createPinia } from 'pinia'
import './styles/fonts.css'
import './styles/tokens.css'

import App from './App.vue'
import router from './router'

const app = createApp(App)

// 漏出 ErrorBoundary 的错误（事件回调 / 异步 / watch）只记录，不再抛成白屏
app.config.errorHandler = (err, instance, info) => {
  console.error('[vue]', info, err)
}

// 预加载的 chunk 404（发版后旧 assets 被清）时，浏览器只会报一个 net error，页面不动。
window.addEventListener('vite:preloadError', (e) => {
  e.preventDefault()
  let last = 0
  try { last = Number(sessionStorage.getItem('qt.reloadAt') || 0) } catch (err) {}
  if (Date.now() - last < 20000) return
  try { sessionStorage.setItem('qt.reloadAt', String(Date.now())) } catch (err) {}
  console.warn('[vite] chunk 已失效，刷新页面')
  location.reload()
})

app.use(createPinia())
app.use(router)
app.mount('#app')
