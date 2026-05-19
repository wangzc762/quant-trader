<template>
  <div class="card stat-card" :data-tip="tip">
    <div class="stat-label">{{ label }}</div>
    <div class="stat-value num" :class="valueClass">{{ value }}</div>
    <div class="stat-sub num" :class="subClass">{{ sub }}</div>
  </div>
</template>

<script setup>
defineProps({
  label: String, value: String, sub: String, tip: String,
  valueClass: { type: String, default: 'neutral' },
  subClass:   { type: String, default: '' },
})
</script>

<style scoped>
.stat-card  { padding:20px; cursor:default; }
.stat-label { font-size:11px;font-family:var(--font-num);letter-spacing:2px;color:var(--text-dim);text-transform:uppercase;margin-bottom:10px;display:block; }
.stat-value { font-size:26px;font-weight:500;line-height:1;margin-bottom:6px; }
.stat-sub   { font-size:12px;color:var(--text-dim); }
</style>
