"""ETF 全市场实时行情备源；净值接口仅用于代码列表，不作交易价格。"""
import logging
import math
import re
import time
from datetime import datetime

import pandas as pd
import requests

logger = logging.getLogger(__name__)
SINA_URL = ('https://vip.stock.finance.sina.com.cn/quotes_service/api/'
            'json_v2.php/Market_Center.getHQNodeData')
SINA_PAGE_SIZE = 100
# 可疑空页的重试次数：上一页满页却突然空页时，先重试再判定为截断。
SINA_EMPTY_RETRY = 3


def _sina_page(page: int, num: int = SINA_PAGE_SIZE, retry_empty: bool = False) -> list:
    """取新浪某一页；retry_empty 时对空页短暂重试，用于区分限流与列表真正结束。

    只有「上一页正好满页」或「第一页」才值得重试：上一页不满页时空页就是正常结束，
    多打两次请求既无意义也会拖慢盘前流程。
    """
    last = []
    for attempt in range(SINA_EMPTY_RETRY if retry_empty else 1):
        response = requests.get(SINA_URL, params={
            'page': page, 'num': num, 'node': 'etf_hq_fund',
            'sort': 'symbol', 'asc': 1}, timeout=12)
        response.raise_for_status()
        batch = response.json()
        if not isinstance(batch, list):
            raise ValueError('新浪 ETF 返回非列表')
        if batch:
            return batch
        last = batch
        if attempt < SINA_EMPTY_RETRY - 1:
            time.sleep(0.5)
    return last


def sina_spot():
    rows = []
    seen = set()
    truncated = False
    for page in range(1, 41):
        # 上一页正好满页（或第一页）时，空页可疑：可能是被限流提前掐断。
        # 上一页不满页时空页就是列表正常结束，不重试、也不算截断
        # （截断成「不满页但非零」的情形由调用方按全市场高水位判定）。
        suspicious = page == 1 or len(rows) % SINA_PAGE_SIZE == 0
        batch = _sina_page(page, retry_empty=suspicious)
        if not batch:
            # 满页之后突然空了 = 分页被提前掐断，不是「列表已结束」。
            # 第一页就空同理（全市场不可能只有 0 条）。
            truncated = suspicious
            break
        codes = {r.get('code') for r in batch}
        if seen & codes:
            raise ValueError('新浪 ETF 分页重复，拒绝不完整市场数据')
        seen.update(codes)
        rows.extend(batch)
    else:
        raise ValueError('新浪 ETF 分页超过上限')
    if truncated:
        raise ValueError(
            f'新浪 ETF 分页被提前掐断（只取到 {len(rows)} 条），拒绝不完整市场数据')
    df = pd.DataFrame(rows).rename(columns={
        'code': '代码', 'name': '名称', 'trade': '最新价',
        'changepercent': '涨跌幅', 'amount': '成交额', 'settlement': '昨收'})
    return validate(df)


def validate(df):
    required = ['代码', '名称', '最新价', '涨跌幅', '成交额']
    if not set(required).issubset(df.columns):
        raise ValueError('ETF 实时行情缺少必要字段')
    df = df.copy()
    df['代码'] = df['代码'].astype(str).str.replace(r'^(sh|sz)', '', regex=True).str.zfill(6)
    for col in ['最新价', '涨跌幅', '成交额']:
        df[col] = pd.to_numeric(df[col], errors='coerce')
    valid = df['代码'].str.fullmatch(r'(5\d{5}|1[56]\d{4})')
    valid &= df['最新价'].map(lambda x: math.isfinite(x) and x > 0)
    valid &= df['成交额'].map(lambda x: math.isfinite(x) and x >= 0)
    valid &= df['涨跌幅'].map(math.isfinite)
    df = df[valid].drop_duplicates('代码')
    if df.empty:
        raise ValueError('ETF 实时行情无有效报价')
    return df


def tencent_spot():
    # 同花顺只提供标的全集；价格、涨跌幅、成交额全部取腾讯盘中报价。
    import akshare as ak
    listing = ak.fund_etf_spot_ths()
    codes = listing['基金代码'].astype(str).str.zfill(6)
    symbols = [('sh' if c.startswith('5') else 'sz') + c for c in codes
               if re.fullmatch(r'(5\d{5}|1[56]\d{4})', c)]
    rows = []
    for offset in range(0, len(symbols), 100):
        response = requests.get('https://qt.gtimg.cn/q=' + ','.join(symbols[offset:offset + 100]), timeout=12)
        response.raise_for_status()
        for payload in re.findall(r'="([^"\n]*)"', response.text):
            fields = payload.split('~')
            if len(fields) < 39:
                continue
            try:
                # 腾讯成交额字段 37 单位为万元；不使用 price * volume 估算。
                stamp = datetime.strptime(fields[30], '%Y%m%d%H%M%S')
                if stamp.date() != datetime.now().date():
                    continue
                rows.append({'代码': fields[2], '名称': fields[1], '最新价': float(fields[3]),
                             '涨跌幅': float(fields[32]), '成交额': float(fields[37]) * 10000,
                             '量比': float(fields[49]) if len(fields) > 49 and fields[49] else float('nan')})
            except (ValueError, IndexError):
                continue
    df = validate(pd.DataFrame(rows))
    if len(df) < len(set(symbols)) * 0.9:
        raise ValueError('腾讯 ETF 报价覆盖不足 90%，拒绝不完整市场数据')
    return df
