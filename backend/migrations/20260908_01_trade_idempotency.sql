-- 迁移：20260908_01 成交幂等键表
-- 背景：实盘成交请求支持幂等键（同一键、同一内容只记一次；前端重试复用同一键）。
-- 应用范围：默认只在隔离测试数据库执行；生产库升级需人工确认后单独执行（见下方回退说明）。
--
-- 执行：
--   mysql -h<host> -P<port> -u<user> -p home < 20260908_01_trade_idempotency.sql
--
-- 回退（生产回退说明：不要通过删除流水回退；如需撤销幂等能力，仅删除本表）：
--   DROP TABLE IF EXISTS trade_idempotency;

CREATE TABLE IF NOT EXISTS trade_idempotency (
  idempotency_key VARCHAR(64)  NOT NULL COMMENT '幂等键（前端生成，重试复用）',
  payload_hash    CHAR(64)     NOT NULL COMMENT '成交内容 SHA-256（防同键异参）',
  kind            VARCHAR(8)   NOT NULL COMMENT 'buy / sell',
  stock_code      VARCHAR(32)  NOT NULL,
  module          VARCHAR(64)  NOT NULL DEFAULT '手动',
  response        JSON         NULL COMMENT '首次成交的返回结果（重试时原样返回）',
  created_at      DATETIME     NOT NULL DEFAULT CURRENT_TIMESTAMP,
  PRIMARY KEY (idempotency_key)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci COMMENT='实盘成交幂等表';