CREATE DATABASE IF NOT EXISTS home DEFAULT CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci;
USE home;
SET NAMES utf8mb4;

CREATE TABLE IF NOT EXISTS holdings (
  id BIGINT PRIMARY KEY AUTO_INCREMENT COMMENT '主键ID',
  module VARCHAR(64) NOT NULL DEFAULT '手动' COMMENT '交易模块或策略名称',
  stock_code VARCHAR(32) NOT NULL COMMENT '证券代码',
  stock_name VARCHAR(128) DEFAULT '' COMMENT '证券名称',
  count INT NOT NULL DEFAULT 0 COMMENT '当前持仓数量',
  avg_cost DECIMAL(18,4) NOT NULL DEFAULT 0 COMMENT '持仓平均成本价',
  cost_amount DECIMAL(18,2) NOT NULL DEFAULT 0 COMMENT '持仓成本金额',
  current_price DECIMAL(18,4) DEFAULT NULL COMMENT '最新价格',
  current_amount DECIMAL(18,2) DEFAULT NULL COMMENT '最新市值',
  change_pct DECIMAL(12,4) DEFAULT 0 COMMENT '当日涨跌幅百分比',
  last_update DATETIME DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP COMMENT '最后更新时间',
  UNIQUE KEY uq_holdings_code_module (stock_code, module),
  KEY idx_holdings_module (module),
  KEY idx_holdings_code (stock_code)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci COMMENT='实盘持仓表';

CREATE TABLE IF NOT EXISTS transactions (
  id BIGINT PRIMARY KEY AUTO_INCREMENT COMMENT '主键ID',
  purchase_date DATE NOT NULL COMMENT '交易日期',
  module VARCHAR(64) NOT NULL DEFAULT '手动' COMMENT '交易模块或策略名称',
  trans_type VARCHAR(16) NOT NULL COMMENT '交易类型：buy/sell',
  stock_code VARCHAR(32) NOT NULL COMMENT '证券代码',
  stock_name VARCHAR(128) DEFAULT '' COMMENT '证券名称',
  amount DECIMAL(18,2) NOT NULL DEFAULT 0 COMMENT '成交金额',
  price DECIMAL(18,4) NOT NULL DEFAULT 0 COMMENT '成交价格',
  quantity INT NOT NULL DEFAULT 0 COMMENT '成交数量',
  created_at DATETIME DEFAULT CURRENT_TIMESTAMP COMMENT '创建时间',
  KEY idx_transactions_date (purchase_date),
  KEY idx_transactions_module (module),
  KEY idx_transactions_code (stock_code)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci COMMENT='实盘交易流水表';

CREATE TABLE IF NOT EXISTS account_summary (
  id INT PRIMARY KEY COMMENT '主键ID，当前固定为1',
  total_investment DECIMAL(18,2) NOT NULL DEFAULT 0 COMMENT '账户总资产（手动维护）',
  available_cash DECIMAL(18,2) NOT NULL DEFAULT 0 COMMENT '可用资金（总资产减持仓市值）',
  total_current_value DECIMAL(18,2) NOT NULL DEFAULT 0 COMMENT '当前持仓总市值',
  total_profit_loss DECIMAL(18,2) NOT NULL DEFAULT 0 COMMENT '总盈亏金额',
  profit_pct DECIMAL(12,4) NOT NULL DEFAULT 0 COMMENT '总收益率百分比',
  update_time DATETIME DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP COMMENT '更新时间'
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci COMMENT='实盘账户汇总表';

CREATE TABLE IF NOT EXISTS daily_profit_loss (
  id BIGINT PRIMARY KEY AUTO_INCREMENT COMMENT '主键ID',
  record_date DATE NOT NULL COMMENT '记录日期',
  module VARCHAR(64) NOT NULL DEFAULT '' COMMENT '交易模块或策略名称',
  stock_code VARCHAR(32) NOT NULL COMMENT '证券代码',
  stock_name VARCHAR(128) DEFAULT '' COMMENT '证券名称',
  holdings_count INT DEFAULT NULL COMMENT '当日持仓数量',
  cost_price DECIMAL(18,4) DEFAULT NULL COMMENT '成本价格',
  current_price DECIMAL(18,4) DEFAULT NULL COMMENT '当日收盘或最新价格',
  cost_amount DECIMAL(18,2) DEFAULT NULL COMMENT '成本金额',
  current_amount DECIMAL(18,2) DEFAULT NULL COMMENT '当日市值',
  profit_loss DECIMAL(18,2) DEFAULT NULL COMMENT '当日持仓盈亏金额',
  profit_loss_pct DECIMAL(12,4) DEFAULT NULL COMMENT '当日持仓盈亏比例百分比',
  update_time DATETIME DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP COMMENT '更新时间',
  UNIQUE KEY uq_daily_pnl (record_date, stock_code, module),
  KEY idx_daily_pnl_date (record_date),
  KEY idx_daily_pnl_code (stock_code)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci COMMENT='每日持仓盈亏记录表';

INSERT INTO account_summary (id, total_investment, total_current_value, total_profit_loss, profit_pct)
VALUES (1, 0, 0, 0, 0)
ON DUPLICATE KEY UPDATE id = id;
