<template>
  <div>
    <div class="page-header">
      <div>
        <div class="page-title">页面不存在<span class="page-kicker">NOT FOUND</span></div>
        <div class="page-subtitle">这个地址没有对应的页面</div>
      </div>
    </div>

    <div class="card nf-card">
      <div class="nf-code">404</div>
      <div class="nf-path">{{ path }}</div>
      <div class="nf-tip">
        页面可能改名了，或者地址打错了。左侧导航里的入口都是通的。
      </div>
      <div class="nf-actions">
        <button class="btn btn-primary" @click="goHome">回总览</button>
        <button class="btn btn-ghost" @click="goBack">返回上一页</button>
      </div>
    </div>
  </div>
</template>

<script setup>
import { computed } from 'vue'
import { useRoute, useRouter } from 'vue-router'

const route  = useRoute()
const router = useRouter()
const path   = computed(() => route.fullPath)
const goHome = () => router.push('/')
const goBack = () => (window.history.length > 1 ? router.back() : router.push('/'))
</script>

<style scoped>
.nf-card { padding: 48px 24px; text-align: center; }
.nf-code {
  font-family: var(--font-num); font-size: 64px; font-weight: 600;
  letter-spacing: 4px; color: var(--qt-accent); opacity: .9; line-height: 1;
}
.nf-path {
  margin-top: 12px; font-family: var(--font-num); font-size: 13px;
  color: var(--qt-text-2); word-break: break-all;
}
.nf-tip { margin-top: 10px; font-size: 13px; color: var(--qt-text-3); }
.nf-actions { margin-top: 24px; display: flex; gap: 10px; justify-content: center; }
</style>
