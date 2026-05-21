import { defineStore } from 'pinia'
import { api } from '../api'

export const usePortfolioStore = defineStore('portfolio', {
  state: () => ({
    portfolio: null,
    nav: [],
    loading: false,
    // 每次后端 price_update 事件时自增，各页面 watch 它来触发实盘数据刷新
    priceUpdateTs: 0,
  }),
  actions: {
    async fetch() {
      this.loading = true
      try {
        const [p, n] = await Promise.all([api.getPortfolio(), api.getNav(90)])
        this.portfolio = p.data
        this.nav = n.data
      } finally {
        this.loading = false
      }
    },
    triggerPriceUpdate() {
      this.priceUpdateTs = Date.now()
    },
  }
})
