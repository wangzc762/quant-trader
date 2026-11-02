// 临时自检：只解析/编译，不写任何产物，跑完即删
import { readFileSync } from 'node:fs'
import { fileURLToPath } from 'node:url'
import { parse, compileScript, compileTemplate, compileStyle } from '@vue/compiler-sfc'
import { parse as parseDom, NodeTypes } from '@vue/compiler-dom'

const filename = fileURLToPath(new URL('./src/views/Stats.vue', import.meta.url))
const source = readFileSync(filename, 'utf8')
const id = 'stats-sfc-check'

const { descriptor, errors: parseErrors } = parse(source, { filename })
console.log('parseErrors:', parseErrors.length)
if (parseErrors.length) {
  console.error(parseErrors)
  process.exit(1)
}
console.log('blocks:', {
  template: !!descriptor.template,
  scriptSetup: !!descriptor.scriptSetup,
  styles: descriptor.styles.length,
  scoped: descriptor.styles.map(s => s.scoped),
})

const script = compileScript(descriptor, { id })
console.log('compileScript: ok, bindings =', Object.keys(script.bindings).length)

const tpl = compileTemplate({
  source: descriptor.template.content,
  filename,
  id,
  compilerOptions: { bindingMetadata: script.bindings },
})
console.log('compileTemplate errors:', tpl.errors.length)
if (tpl.errors.length) {
  console.error(tpl.errors)
  process.exit(1)
}

const code = tpl.code
const must = ['review-type-body', 'review-blocked-body', 'stats-detail-body',
  'aria-expanded', '"button"', 'sec-head', 'blocked-toggle', 'toggleSect', 'vShow']
for (const m of must) {
  if (!code.includes(m)) {
    console.error('MISSING in render output:', m)
    process.exit(1)
  }
}
console.log('render fn chars:', code.length, '| all markers present')

// 结构自检：三个折叠开关都必须是 <button type="button"> + :aria-expanded + aria-controls，
// 且 aria-controls 指向的节点存在、并用 v-show 切换（不删 DOM、不动数字）。
const ast = parseDom(descriptor.template.content)
const byId = new Map()
const toggleButtons = []

function walk(node) {
  if (!node || typeof node !== 'object') return
  if (node.type === NodeTypes.ELEMENT) {
    const attrs = node.props.filter(p => p.type === NodeTypes.ATTRIBUTE)
    const dirs = node.props.filter(p => p.type === NodeTypes.DIRECTIVE)
    const attr = name => attrs.find(a => a.name === name)?.value?.content
    const dir = name => dirs.find(d => d.name === name)
    if (attr('id')) byId.set(attr('id'), node)
    if (dir('show')) node.__vShow = true
    if (node.tag === 'button' && attr('aria-controls')) toggleButtons.push({ node, attr, dir })
  }
  for (const child of node.children || []) walk(child)
  for (const branch of node.branches || []) walk(branch)
}
walk(ast)

const wanted = ['review-type-body', 'review-blocked-body', 'stats-detail-body']
const all = toggleButtons.map(t => t.attr('aria-controls'))
console.log('buttons with aria-controls:', all)
const found = all.filter(a => wanted.includes(a))
const help = all.filter(a => !wanted.includes(a))
console.log('collapse toggles:', found, '| untouched help toggles:', help)
if (found.length !== wanted.length) {
  console.error('expected', wanted.length, 'collapse toggles, got', found.length)
  process.exit(1)
}
if (help.join(',') !== 'metric-help,blocked-help') {
  console.error('口径 help buttons changed unexpectedly:', help)
  process.exit(1)
}
for (const t of toggleButtons.filter(x => wanted.includes(x.attr('aria-controls')))) {
  if (t.attr('type') !== 'button') {
    console.error('button missing type="button":', JSON.stringify(t.node.loc.start))
    process.exit(1)
  }
  const expAttr = t.node.props.find(p => p.type === NodeTypes.DIRECTIVE && p.name === 'bind' && p.arg?.content === 'aria-expanded')
  if (!expAttr) {
    console.error('button missing :aria-expanded:', t.attr('aria-controls'))
    process.exit(1)
  }
  const target = byId.get(t.attr('aria-controls'))
  if (!target) { console.error('aria-controls target missing:', t.attr('aria-controls')); process.exit(1) }
  if (!target.__vShow) { console.error('aria-controls target not v-show:', t.attr('aria-controls')); process.exit(1) }
  console.log(`  ok: ${t.attr('aria-controls')} <- :aria-expanded=${JSON.stringify(expAttr.exp?.content)} (target uses v-show)`)
}

for (const [i, style] of descriptor.styles.entries()) {
  const out = compileStyle({ source: style.content, filename, id, scoped: style.scoped })
  console.log(`compileStyle[${i}] errors:`, out.errors.length)
  if (out.errors.length) {
    console.error(out.errors)
    process.exit(1)
  }
}

console.log('OK')
