import { readFileSync } from 'node:fs'
const p = new URL('./src/views/Stats.vue', import.meta.url)
const s = readFileSync(p, 'utf8')
const crlf = (s.match(/\r\n/g) || []).length
const lf = (s.match(/\n/g) || []).length
const lone = lf - crlf
console.log({ crlf, totalLf: lf, loneLf: lone })
const lines = s.split(/\r?\n/)
const mixed = []
lines.forEach((l, i) => {
  // 标记：行尾是否 \r（split 后无 \r，改用原串位置判断）
})
// 逐行检查原始换行符
let idx = 0
s.split(/(?<=\n)/).forEach((chunk, i) => {
  if (chunk.endsWith('\n') && !chunk.endsWith('\r\n')) mixed.push(i + 1)
})
console.log('LF-only line numbers:', mixed.slice(0, 40), 'count =', mixed.length)
