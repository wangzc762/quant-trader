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

app.use(createPinia())
app.use(router)
app.mount('#app')
