"""ETF 全市场实时行情备源；净值接口仅用于代码列表，不作交易价格。"""
import logging
import math
import re
from datetime import datetime

import pandas as pd
import requests

logger = logging.getLogger(__name__)
SINA_URL = ('https://vip.stock.finance.sina.com.cn/quotes_service/api/'
            'json_v2.php/Market_Center.getHQNodeData')


def sina_spot():
    rows = []
    seen = set()
    for page in range(1, 41):
        response = requests.get(SINA_URL, params={
            'page': page, 'num': 100, 'node': 'etf_hq_fund',
            'sort': 'symbol', 'asc': 1}, timeout=12)
        response.raise_for_status()
        batch = response.json()
        if not isinstance(batch, list):
            raise ValueError('新浪 ETF 返回非列表')
        if not batch:
            break
        codes = {r.get('code') for r in batch}
        if seen & codes:
            raise ValueError('新浪 ETF 分页重复，拒绝不完整市场数据')
        seen.update(codes)
        rows.extend(batch)
    else:
        raise ValueError('新浪 ETF 分页超过上限')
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
