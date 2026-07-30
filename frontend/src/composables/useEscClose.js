import { watch, onUnmounted } from 'vue'

/**
 * 弹窗打开时按 Esc 关闭。
 *
 * 只在弹窗真的打开时才挂监听、关掉就摘掉 —— 不留常驻的全局 keydown。
 * 注意：本项目的弹窗都带遮罩，不会两个同时打开；真出现嵌套弹窗时，
 * window 层的监听器无法判断谁在最上层，需要改成栈式管理。
 *
 * @param isOpen  ref/computed，或返回布尔的函数，表示弹窗是否打开
 * @param close   关闭回调
 */
export function useEscClose(isOpen, close) {
  const onKey = e => {
    if (e.key === 'Escape') close()
  }

  const detach = () => window.removeEventListener('keydown', onKey)

  watch(
    () => (typeof isOpen === 'function' ? isOpen() : isOpen.value),
    open => {
      detach()                        // 先摘再挂，防止重复绑定
      if (open) window.addEventListener('keydown', onKey)
    },
    { immediate: true },
  )

  onUnmounted(detach)
}
