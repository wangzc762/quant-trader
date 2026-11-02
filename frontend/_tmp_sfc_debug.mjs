import { readFileSync } from 'node:fs'
import { fileURLToPath } from 'node:url'
import { parse } from '@vue/compiler-sfc'
import { parse as parseDom, NodeTypes } from '@vue/compiler-dom'

const filename = fileURLToPath(new URL('./src/views/Stats.vue', import.meta.url))
const source = readFileSync(filename, 'utf8')
const { descriptor } = parse(source, { filename })
const { ast, errors } = parseDom(descriptor.template.content)
console.log('dom parse errors:', errors.length, '| NodeTypes.ELEMENT =', NodeTypes.ELEMENT)

let elements = 0
const buttons = []
function walk(node) {
  if (!node || typeof node !== 'object') return
  if (node.type === NodeTypes.ELEMENT) {
    elements++
    if (node.tag === 'button') {
      const attrs = node.props.filter(p => p.type === NodeTypes.ATTRIBUTE).map(a => a.name)
      const dirs = node.props.filter(p => p.type === NodeTypes.DIRECTIVE).map(d => `${d.name}:${d.arg?.content ?? ''}`)
      buttons.push({ attrs, dirs })
    }
  }
  for (const child of node.children || []) walk(child)
  for (const branch of node.branches || []) walk(branch)
}
walk(ast)
console.log('elements visited:', elements)
console.log('buttons:', buttons)
