import { defineStore } from 'pinia'
import { api } from '../api'

export const usePortfolioStore = defineStore('portfolio', {
  state: () => ({
    portfolio: null,
    nav: [],
    loading: false,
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
    }
  }
})
