<template>
  <div class="card stat-card" :class="{ clickable }" :data-tip="tip" @click="clickable && $emit('click')">
    <div class="stat-label">{{ label }}<span v-if="clickable" class="stat-action">+</span></div>
    <div class="stat-value num" :class="valueClass">{{ value }}</div>
    <div class="stat-sub" :class="subClass">{{ sub }}</div>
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
/* v3：标签小号大写、数字放大到 30px 并收紧字距，副行用正文字体而不是等宽 */
.stat-card  { padding:18px 20px 16px; cursor:default; }
.stat-card.clickable { cursor:pointer; transition:border-color .2s, background .2s; }
.stat-card.clickable:hover { border-color:var(--qt-accent-border); }
.stat-label {
  font-size:10.5px; font-family:var(--qt-font-ui); font-weight:600;
  letter-spacing:.12em; color:var(--qt-text-3); text-transform:uppercase;
  margin-bottom:9px; display:flex; align-items:center; gap:6px;
}
.stat-action {
  display:inline-flex; align-items:center; justify-content:center;
  width:15px; height:15px; border-radius:5px;
  background:var(--qt-accent-bg-strong); color:var(--qt-accent);
  font-size:11px; font-weight:700; line-height:1; cursor:pointer;
}
.stat-value {
  font-size:29px; font-weight:650; line-height:1.05; margin-bottom:5px;
  letter-spacing:-.025em; font-variant-numeric:tabular-nums;
  font-family:var(--qt-font-ui);
}
.stat-sub { font-size:11.5px; color:var(--qt-text-3); letter-spacing:.01em; }
</style>
