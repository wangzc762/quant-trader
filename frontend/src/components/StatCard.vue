<template>
  <div class="card stat-card" :class="{ clickable }" :data-tip="tip" @click="clickable && $emit('click')">
    <div class="stat-label">{{ label }}<span v-if="clickable" class="stat-action">+</span></div>
    <div class="stat-value num" :class="valueClass">{{ value }}</div>
    <div class="stat-sub num" :class="subClass">{{ sub }}</div>
  </div>
</template>

<script setup>
defineProps({
  label: String, value: String, sub: String, tip: String,
  valueClass: { type: String, default: 'neutral' },
  subClass:   { type: String, default: '' },
  clickable:  { type: Boolean, default: false },
})
defineEmits(['click'])
</script>

<style scoped>
.stat-card  { padding:20px; cursor:default; }
.stat-card.clickable { cursor:pointer; transition:border-color .2s; }
.stat-card.clickable:hover { border-color:var(--amber); }
.stat-label { font-size:11px;font-family:var(--font-num);letter-spacing:2px;color:var(--text-dim);text-transform:uppercase;margin-bottom:10px;display:flex;align-items:center;gap:6px; }
.stat-action { display:inline-flex;align-items:center;justify-content:center;width:16px;height:16px;border-radius:4px;background:rgba(240,165,0,0.15);color:var(--amber);font-size:12px;font-weight:700;line-height:1;cursor:pointer; }
.stat-value { font-size:26px;font-weight:500;line-height:1;margin-bottom:6px; }
.stat-sub   { font-size:12px;color:var(--text-dim); }
</style>
