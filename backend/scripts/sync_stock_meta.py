"""股票元数据同步：把「代码 → 上市日期」落进 Mongo `stock_meta`。

为什么需要
----------
回测池 277 只里 84 只个股都「活到今天且有三年数据」——这是存活偏差 + 新股
偏差：2023-11 之后上市的票不该出现在 2023-11 的候选里，可它们现在就在。
按日期过滤 universe 需要一份独立的上市日期表，而 Mongo 里原本没有任何股票
元数据集合（17 个集合全是行情 / 选股 / 配置）。这个脚本补的就是这份表：
`_id = code`，字段 `code / name / list_date / market / source / updated_at`。

数据来源（一次全市场，绝不逐只查）
----------------------------------
- 沪市 `akshare.stock_info_sh_name_code(symbol="主板A股")`
  → 证券代码 / 证券简称 / 上市日期（该列在 1.18 里已经是 `datetime.date`）
- 深市 `akshare.stock_info_sz_name_code(symbol="A股列表")`
  → A股代码 / A股简称 / A股上市日期
- 科创板 `akshare.stock_info_sh_name_code(symbol="科创板")`
  → 列名与沪市完全相同（证券代码 / 证券简称 / 上市日期），只是 symbol 不同
- 北交所 `akshare.stock_info_bj_name_code()`
  → 证券代码 / 证券简称 / 上市日期；老版本可能叫 代码 / 名称 / 上市时间
- ETF 没有「全市场列表」接口：逐个调
  `akshare.fund_etf_hist_em(symbol=code, period="daily", start_date="19900101",
  end_date=<今天>, adjust="")`，日线里最早的一根 ≈ 上市日。代码清单必须显式
  给出（`--etf-codes` / `--etf-from-file`），脚本不连库自己猜。

ETF 是唯一「逐只查」的来源，所以放在线程池里（默认 4 个 worker）；单只失败 /
空表只跳过并计数，不影响其它 ETF。

ETF 清单只认代码前缀
--------------------
`--etf-codes` / `--etf-from-file` 里混进个股是真实事故的成因：2026-11 有人把 84
只个股写进了 ETF 清单，旧的 `etf_records` 照单全收，把它们全标成
`market="etf"`。现在 `etf_records` 逐条过 `instrument_kind.is_etf_code`，不是
ETF 的代码**不造记录**；`main` 还会在抓取前先过滤一遍清单（省掉对个股的无谓
请求）并打印 `ETF 清单跳过非 ETF X 只`。空清单 / 全非 ETF 只是「没有 ETF 可
写」，不是错误，不写库也不改退出码。

akshare 换版本时列名会变（"上市日期" / "A股上市日期" / "上市时间" 都见过），
所以列名一律走候选列表匹配：匹配不到**不算错**，整条跳过并计入「跳过 J 条」。
宁可少几条元数据（`listed_before` 会把它排除在外，属于「宁可漏不可错」），
也不要因为一个改名的列让整个同步挂掉。

抓取层可注入
------------
`fetch_rows(sh_fetch=None, sz_fetch=None)` 的两个 fetcher 都可替换。模块导入期
**不** import akshare（真实导入放在 `_default_*_fetch` 里），所以本机没装包、
或测试里不能联网时，传两个返回假数据的函数就能跑完整条解析/写库链路。

写库是幂等的
------------
先读回 `stock_meta`、`merge_meta` 合并、`changed_fields` 算差异，只对真有变化
的文档发 `$set`。内容没变时**一个写操作都不发**（`updated_at` 也不会被刷新），
所以每天跑一次不会把整张表刷成新时间，也不会产生无意义的脏写。

`merge_meta` 对 `list_date` 有一条额外规矩：同一代码已有日期时，新值**只有更早**
才覆盖。ETF 的「历史首日」、以及重复运行时的抓取抖动都可能把日期改晚；上市日期
改晚会让本该在候选里的老股突然消失，改早则可能把新股放进历史窗口。所以日期
只向前收敛，其余字段（name / source / updated_at）仍旧只在真的变化时写。

`market` 只信代码前缀
--------------------
`merge_meta` 写 `market` 前先按 `instrument_kind.market_of(code)` 校验：记录自称
`etf` 但代码前缀不是 ETF 的，整条拒绝写入（计入 `rejected`，统计行尾部打印
`拒绝 X 条`），绝不把个股改成 ETF；任何与 `market_of` 不一致的记录都不许覆盖
已有 `market` —— 只有文档缺这一项时才补，且补的是前缀判定出来的规范值。

修复历史脏数据
--------------
    python -m backend.scripts.sync_stock_meta --repair-market            # dry-run
    python -m backend.scripts.sync_stock_meta --repair-market --apply    # 真写

`--repair-market` 只读库、不抓网络：扫描 `stock_meta`，把 `market` 与
`market_of(code)` 不一致的文档按前缀回填。默认 dry-run（打印待修条数与样例，
一个写操作都不发）；必须显式加 `--apply` 才写库，`--dry-run` 优先于 `--apply`。
`unknown`（B 股、9 开头等前缀判不出的代码）一律跳过并计数。统计行形如
`修复 market：待修 N 条 / 已修 M 条 / 跳过 K 条`。

跑法
----
    python -m backend.scripts.sync_stock_meta --dry-run
    python -m backend.scripts.sync_stock_meta --market sh --limit 20 --dry-run
    python -m backend.scripts.sync_stock_meta --dry-run --include-star --include-bj
    python -m backend.scripts.sync_stock_meta --include-etf --etf-codes 510300,159915
    python -m backend.scripts.sync_stock_meta --include-etf --etf-from-file etf_codes.txt
    python -m backend.scripts.sync_stock_meta --json stock_meta.json
    python -m backend.scripts.sync_stock_meta --repair-market
    python -m backend.scripts.sync_stock_meta --repair-market --apply

退出码：0 成功；1 写库 / 写 JSON 异常；2 参数错误、ETF 清单读不了，或所选市场
抓取全失败。
"""
from __future__ import annotations

import argparse
import json
import logging
import sys
from collections.abc import Mapping
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import date, datetime

from backend.engine.instrument_kind import is_etf_code, market_of

logger = logging.getLogger(__name__)

COLL = "stock_meta"           # Mongo 集合名（_id = 6 位代码）
BATCH_SIZE = 500              # 单次 bulk_write 的条数上限
DEFAULT_MARKET = "all"
SAMPLE_SIZE = 5               # --dry-run 打印的样例条数

# 写库时参与「有没有变化」比较的字段。`updated_at` 故意不在里面：
# 它是写入的副产物，不是内容；把它算进来会让每次运行都变成一次真实修改。
CONTENT_FIELDS = ("code", "name", "list_date", "market", "source")

# ETF 日线的日期列：akshare 用中文 "日期"，某些版本 / 手工表可能用 "date"。
ETF_DATE_COLUMNS = ("日期", "date")

# 列名候选表。顺序有意义：把当前版本（akshare 1.18）真实返回的列名放最前，
# 老版本 / 新版本的变体按可能性排在后面。键 "all" 是未知市场时的兜底。
CODE_COLUMNS = {
    "sh": ("证券代码", "A股代码", "股票代码", "代码"),
    "sz": ("A股代码", "证券代码", "股票代码", "代码"),
    "star": ("证券代码", "A股代码", "股票代码", "代码"),
    "bj": ("证券代码", "A股代码", "股票代码", "代码"),
    "etf": ("证券代码", "代码", "code"),
    "all": ("证券代码", "A股代码", "股票代码", "代码"),
}
NAME_COLUMNS = {
    "sh": ("证券简称", "A股简称", "股票简称", "简称", "名称"),
    "sz": ("A股简称", "证券简称", "股票简称", "简称", "名称"),
    "star": ("证券简称", "A股简称", "股票简称", "简称", "名称"),
    "bj": ("证券简称", "A股简称", "股票简称", "简称", "名称"),
    "etf": ("证券简称", "简称", "名称", "name"),
    "all": ("证券简称", "A股简称", "股票简称", "简称", "名称"),
}
DATE_COLUMNS = {
    "sh": ("上市日期", "上市时间", "A股上市日期"),
    "sz": ("A股上市日期", "上市日期", "上市时间"),
    "star": ("上市日期", "上市时间", "A股上市日期"),
    "bj": ("上市日期", "上市时间", "A股上市日期", "挂牌日期"),
    "etf": ("上市日期", "上市时间", "日期", "date", "list_date"),
    "all": ("上市日期", "A股上市日期", "上市时间"),
}
SOURCES = {
    "sh": "akshare.stock_info_sh_name_code",
    "sz": "akshare.stock_info_sz_name_code",
    "star": "akshare.stock_info_sh_name_code",      # 同一函数，symbol="科创板"
    "bj": "akshare.stock_info_bj_name_code",
    "etf": "akshare.fund_etf_hist_em",
}
MARKET_LABEL = {"sh": "沪市", "sz": "深市", "star": "科创板",
                "bj": "北交所", "etf": "ETF"}


class ParsedRows(list):
    """解析结果：本体就是 `list[dict]`，额外挂两个计数。

    为什么不用「返回 (rows, stats)」：调用方（CLI、后续 universe 过滤）拿到
    的就是一份行清单，多一个元组只会让每处解包都变难看。列表子类的代价只是
    「不是一个纯 list」，`len()` / 切片 / 迭代 / `==` 全都照旧。

    属性：
    - `skipped`：缺代码或日期的行数（含脏行）；
    - `duplicates`：同一代码出现多次的次数（同一代码以后者为准）；
    - `non_etf`：ETF 清单里被前缀判定挡掉的非 ETF 代码数（这些代码不造记录，
      和「缺代码 / 日期」分开计，否则统计行的口径会混）。
    """

    def __init__(self, rows=(), *, skipped: int = 0, duplicates: int = 0,
                 non_etf: int = 0):
        super().__init__(rows)
        self.skipped = int(skipped)
        self.duplicates = int(duplicates)
        self.non_etf = int(non_etf)

    def truncated(self, limit: int) -> "ParsedRows":
        """只留前 `limit` 条（0 或负数表示不截断），计数保持不变。"""
        if not limit or limit >= len(self):
            return self
        return ParsedRows(self[:limit], skipped=self.skipped,
                          duplicates=self.duplicates, non_etf=self.non_etf)

    def absorb(self, other) -> "ParsedRows":
        """并入另一批行的同时累加它的计数（`other` 没有计数就当 0），返回自身。"""
        super().extend(other)
        self.skipped += int(getattr(other, "skipped", 0) or 0)
        self.duplicates += int(getattr(other, "duplicates", 0) or 0)
        self.non_etf += int(getattr(other, "non_etf", 0) or 0)
        return self

    def extend(self, rows) -> None:
        """并入行，并顺手接过 `rows` 上的计数。

        重写 `extend` 是因为漏加法太容易了：沪市、深市各解析一次再拼接，忘掉
        `skipped += ...` 就会让统计行报出「跳过 0 条」，而实际跳过了一整批缺日期
        的行。把累加放进 `extend` 之后，`a.extend(b)` 的语义就是「合并两份结果」，
        调用方不需要记得补计数。
        """
        self.absorb(rows)


class ListingDates(dict):
    """ETF 上市日结果：本体是 `{code: YYYY-MM-DD}`，额外挂三个计数。

    为什么仍是 dict：调用方要的就是一份 `code → 日期` 的映射，用元组返回只会让
    每处解包变难看（和 `ParsedRows` 用 list 子类是同一个理由）。

    属性：
    - `requested`：去重后的请求只数；
    - `failed`：抓取抛异常的只数；
    - `empty`：返回空表 / 没有可用日期列的只数；
    - `skipped`：`failed + empty`，CLI 打印「成功 X / 跳过 Y」用。
    """

    def __init__(self, *args, requested: int = 0, failed: int = 0,
                 empty: int = 0, **kwargs):
        super().__init__(*args, **kwargs)
        self.requested = int(requested)
        self.failed = int(failed)
        self.empty = int(empty)

    @property
    def skipped(self) -> int:
        return self.failed + self.empty


# ── 纯函数：归一化 / 解析 / 合并 / 过滤 / 汇总 ──────────────────────────────

def normalize_code(raw) -> str:
    """把各种写法的股票代码归一成 6 位数字，非法返回 ""。

    支持 `600519` / `"600519"` / `"sh600519"` / `"600519.SH"` / `" 600519 "`。
    刻意**不**给不足 6 位的数字补零：源数据里 `"1"` 到底是被 Excel 吃掉前导零
    的 `000001`、还是别的什么，无从判断；补零等于凭空造一只股票，而错一位
    就会把新股当成老股放进 universe —— 这里一律判非法。
    """
    if raw is None:
        return ""
    if isinstance(raw, float):
        # pandas 读到纯数字列时会给出 float（600519.0）；只接受整数值
        if raw != raw or not raw.is_integer():      # NaN / 600519.5
            return ""
        text = str(int(raw))
    else:
        text = str(raw).strip()
    if not text:
        return ""
    text = text.upper()
    if text[:2] in ("SH", "SZ"):
        text = text[2:]
    text = text.lstrip(".:-_ ").strip()             # "sh.600519" / "sz600519"
    if text.endswith(".SH") or text.endswith(".SZ"):
        text = text[:-3]
    text = text.strip()
    return text if len(text) == 6 and text.isdigit() else ""


def normalize_date(raw) -> str:
    """把各种写法的日期归一成 `YYYY-MM-DD`，非法返回 ""。

    接受的形状：`"2020-01-02"`、`"20200102"`、`"2020/1/2"`、`datetime` / `date`，
    以及带时间的 `"2020-01-02 00:00:00"`（只取前半段）。`2020-02-30` 这种
    「格式对、日子不存在」的值按非法处理 —— strptime 会替我们挡住。
    """
    if raw is None:
        return ""
    if isinstance(raw, datetime):        # 含 pandas.Timestamp（它是 datetime 子类）
        return raw.strftime("%Y-%m-%d")
    if isinstance(raw, date):
        return raw.strftime("%Y-%m-%d")
    text = str(raw).strip()
    if not text or text.lower() in ("nan", "nat", "none", "null"):
        return ""
    text = text.split(" ", 1)[0].strip()        # "2020-01-02 00:00:00" → 前半段
    for fmt in ("%Y-%m-%d", "%Y%m%d", "%Y/%m/%d"):
        try:
            return datetime.strptime(text, fmt).strftime("%Y-%m-%d")
        except ValueError:
            continue
    return ""


def _parse_code_list(text) -> list[str]:
    """把 `"510300,159915"` / 多行文本拆成 6 位代码（保持首次出现顺序）。

    纯归一化：非法代码（不足 6 位、含字母）直接丢，不去猜它是不是丢了前导零。
    """
    codes: list[str] = []
    seen: set[str] = set()
    for token in str(text or "").replace(",", " ").replace(";", " ").split():
        code = normalize_code(token)
        if code and code not in seen:
            seen.add(code)
            codes.append(code)
    return codes


def _text(value) -> str:
    """取字符串值：None / NaN 一律空串，两端空白去掉。"""
    if value is None:
        return ""
    if isinstance(value, float) and value != value:      # NaN
        return ""
    return str(value).strip()


def _as_rows(rows) -> list:
    """把入参摊平成「一行一个 dict」的列表。

    上游给的是 DataFrame（akshare 默认返回），测试和 `--json` 回灌给的是
    list[dict]。这里两种都吃，认不出来就当空表 —— 解析层不该因为形状不对抛异常。
    """
    if rows is None:
        return []
    if isinstance(rows, Mapping):
        return [rows]
    if not isinstance(rows, (list, tuple)):
        to_dict = getattr(rows, "to_dict", None)
        if callable(to_dict):
            try:
                return list(to_dict("records"))
            except (TypeError, ValueError):
                return []
        return []
    return list(rows)


def _cell(row: Mapping, candidates) -> object:
    """按候选列名取值：返回第一个「非空」的值，全空返回 None。

    不能只取「第一个存在的列」：某些版本会同时给出 `上市日期` 与
    `A股上市日期`，而其中一个可能是空列 —— 那样会白白丢掉整行。
    """
    for column in candidates:
        if column not in row:
            continue
        value = row.get(column)
        if value is None:
            continue
        if isinstance(value, float) and value != value:      # NaN
            continue
        if isinstance(value, str) and not value.strip():
            continue
        return value
    return None


def parse_rows(rows, market) -> ParsedRows:
    """把一批原始行解析成 `stock_meta` 文档清单。

    每条形如 `{"code", "name", "list_date", "market", "source"}`：
    - 缺代码或缺上市日期的整条跳过（计入 `skipped`），不抛异常；
    - 同一代码出现多次时**以后者为准**（后出现的覆盖前者），并计入 `duplicates`。

    列名按 `market` 选候选表（见 `CODE_COLUMNS` / `NAME_COLUMNS` /
    `DATE_COLUMNS`）：`sh` / `sz` 是原有市场，`star` 的列名与 `sh` 相同，
    `bj` 按 akshare 真实返回（并容忍 `代码 / 名称 / 上市时间` 这类旧名），
    `etf` 则接受已经构造好的文档形状（`code / name / list_date`）。未知市场
    用 "all" 那份兜底。
    """
    key = _text(market).lower()
    code_columns = CODE_COLUMNS.get(key) or CODE_COLUMNS["all"]
    name_columns = NAME_COLUMNS.get(key) or NAME_COLUMNS["all"]
    date_columns = DATE_COLUMNS.get(key) or DATE_COLUMNS["all"]
    source = SOURCES.get(key, "akshare")

    out: dict[str, dict] = {}
    skipped = duplicates = 0
    for row in _as_rows(rows):
        if not isinstance(row, Mapping):
            skipped += 1
            continue
        code = normalize_code(_cell(row, code_columns))
        list_date = normalize_date(_cell(row, date_columns))
        if not code or not list_date:
            skipped += 1
            continue
        doc = {
            "code": code,
            "name": _text(_cell(row, name_columns)),
            "list_date": list_date,
            "market": key,
            "source": source,
        }
        if code in out:
            duplicates += 1
        out[code] = doc          # 同代码后者覆盖前者 = 「以后者为准」
    return ParsedRows(out.values(), skipped=skipped, duplicates=duplicates)


def _should_update_list_date(old_value, new_value) -> bool:
    """`merge_meta` 的日期裁决：新值合法，且比旧值更早（旧值非法时例外）。

    相等**不算**更早：重复运行不应该产生写入，也不该把老记录里非标准写法
    （`2001/8/27`）刷成标准写法 —— 那是格式漂移，不是内容变化。旧值缺失 /
    非法时才允许补写，这样脏数据还有被修好的机会。
    """
    old_date = normalize_date(old_value)
    new_date = normalize_date(new_value)
    if not new_date:
        return False
    if not old_date:
        return True
    return new_date < old_date


def _market_value(code: str, declared, current) -> tuple[bool, str]:
    """`merge_meta` 的市场裁决：返回 `(是否写, 写成什么)`。

    口径一律来自 `market_of(code)`（代码前缀不会说谎）：
    - 记录自称的市场与前缀一致 → 写，值取前缀判定结果（落库的永远是规范值）；
    - 不一致 → **绝不覆盖已有值**；只有现有文档缺这一项时才补，补的也是前缀
      判定值（前缀判不出 `unknown` 时只能沿用记录自带的值，否则就是编造）；
    - 自称 `etf` 但前缀不是 ETF 的记录在 `merge_meta` 里已经被整条拒绝，不会
      走到这里。

    非 `etf` 的误标（例如把 000001 写成 `sh`）只保护 `market` 一个字段：名称 /
    日期仍可正常更新，否则一条标签错误会让整条元数据永远停在旧值。
    """
    expected = market_of(code)
    current_text = _text(current).lower()
    declared_text = _text(declared).lower()

    if expected == "unknown":
        if current_text:
            return False, current_text
        return bool(declared_text), declared_text

    if declared_text == expected:
        return True, expected

    if current_text:
        return False, current_text
    return True, expected


class MergedMeta(dict):
    """`merge_meta` 的结果：本体是 `{code: 文档}`，额外挂 `rejected` 计数。

    为什么仍是 dict：调用方要的就是一份 `code → 文档` 的映射，多返回一个元组
    会让每处解包都变难看（和 `ParsedRows` / `ListingDates` 同一个理由）。

    属性：
    - `rejected`：记录自称 `etf` 但 `market_of(code) != "etf"`，因而整条拒绝
      写入的条数（真实事故里那 84 只个股就靠这个计数暴露出来）。
    """

    def __init__(self, *args, rejected: int = 0, **kwargs):
        super().__init__(*args, **kwargs)
        self.rejected = int(rejected)


def merge_meta(existing: dict[str, dict], incoming: list[dict]) -> MergedMeta:
    """把新解析的记录并进已有元数据，返回**新的** `MergedMeta`（不改入参）。

    六条规矩：
    1. `incoming` 里没有的字段不删 —— 老记录上的 `updated_at`、以及将来可能
       加进来的备注类字段，都必须留着；
    2. 只有值真的不同才覆盖，所以「内容没变」的文档合并后与原对象完全相等，
       写库层据此跳过，不产生脏写；
    3. `list_date` 只向前收敛：已有合法日期时，**只有更早**的新值才覆盖。
       ETF 用「历史首日」当上市日、抓取抖动都可能把日期改晚，而改晚会把本该
       在候选里的老股排除掉；宁可漏更新，也不能让日期漂移；
    4. `market == "etf"` 但 `market_of(code) != "etf"` 的记录整条拒绝：个股
       绝不能被 ETF 清单改成 ETF（2026-11 的 84 只就是这么脏的），计入
       `rejected`；
    5. 其余 `market` 与 `market_of` 不一致的记录不许覆盖已有 `market`，只在
       文档缺这一项时补前缀判定值（见 `_market_value`）；
    6. 新代码直接加入，已有代码原地更新内容。
    """
    merged: dict[str, dict] = {}
    for code, doc in (existing or {}).items():
        key = _text(code)
        merged[key] = dict(doc) if isinstance(doc, Mapping) else doc

    rejected = 0
    for doc in incoming or []:
        if not isinstance(doc, Mapping):
            continue
        code = normalize_code(doc.get("code"))
        if not code:
            continue
        declared_market = _text(doc.get("market")).lower()
        if declared_market == "etf" and market_of(code) != "etf":
            rejected += 1
            logger.warning("拒绝把 %s 的 market 写成 etf（代码前缀判定为 %s）",
                           code, market_of(code))
            continue                 # 整条不写入：个股一个字段都不该被 ETF 记录碰
        old = merged.get(code)
        base = dict(old) if isinstance(old, Mapping) else {}
        changed = old is None
        for field in CONTENT_FIELDS:
            if field == "code":
                continue
            value = doc.get(field)
            if value is None or value == "":
                continue             # incoming 没给这一项 → 不覆盖
            if field == "market":
                write, value = _market_value(code, declared_market,
                                             base.get("market"))
                if not write:
                    continue         # 与 market_of 不一致：不许覆盖已有值
            elif field == "list_date":
                if not _should_update_list_date(base.get(field), value):
                    continue         # 更晚 / 同一天 / 非法：都不覆盖
                value = normalize_date(value)
            if base.get(field) != value:
                base[field] = value
                changed = True
        base["code"] = code
        if changed:
            merged[code] = base
    return MergedMeta(merged, rejected=rejected)


def changed_fields(old: dict | None, new: dict | None) -> dict:
    """`new` 相对 `old` 有变化的字段（`old` 为空时返回全部内容字段）。

    `_id` / `updated_at` / 其它下划线开头的键不参与比较：前者是主键，
    后两者是写入的副产物。没有任何变化时返回空 dict。
    """
    old = old if isinstance(old, Mapping) else {}
    new = new if isinstance(new, Mapping) else {}
    diff: dict = {}
    for key, value in new.items():
        if key.startswith("_") or key == "updated_at":
            continue
        if old.get(key) != value:
            diff[key] = value
    return diff


def listed_before(meta: dict[str, dict], date_text: str) -> set[str]:
    """返回 `list_date <= date_text` 的代码集合。

    缺失 / 非法的 `list_date` **不进**集合 —— 宁可漏掉一只老股，也不要把一只
    尚未上市的新股放进历史候选里（后者会凭空抬高回测收益，属于正确性问题）。
    """
    cutoff = normalize_date(date_text)
    if not cutoff:
        return set()
    out: set[str] = set()
    for code, doc in (meta or {}).items():
        if not isinstance(doc, Mapping):
            continue
        list_date = normalize_date(doc.get("list_date"))
        if not list_date or list_date > cutoff:
            continue
        key = normalize_code(doc.get("code") or code)
        if key:
            out.add(key)
    return out


def summarize(parsed, written, *, rejected: int | None = None) -> dict:
    """统计：`{"total","sh","sz","star","bj","etf","written","skipped","duplicates"}`。

    `rejected` 只有**显式传入**时才进结果（`None` = 老契约，键不出现）。这样
    `summarize(parsed, n)` 旧调用的返回值与 `stats_line` 输出逐字节不变，
    老断言（包括整行 `assertEqual`）不会被新字段打破；`main` 总是显式传
    `rejected`（0 也传），所以 CLI 统计行永远能看到这一项。
    """
    rows = list(parsed or [])

    def count(market: str) -> int:
        return sum(1 for r in rows if isinstance(r, Mapping) and r.get("market") == market)

    summary = {
        "total": len(rows),
        "sh": count("sh"),
        "sz": count("sz"),
        "star": count("star"),
        "bj": count("bj"),
        "etf": count("etf"),
        "written": int(written or 0),
        "skipped": int(getattr(parsed, "skipped", 0) or 0),
        "duplicates": int(getattr(parsed, "duplicates", 0) or 0),
    }
    if rejected is not None:
        summary["rejected"] = int(rejected)
    return summary


def stats_line(summary: dict) -> str:
    """一行统计（格式固定，运维日志和测试都按这一行 grep）。

    新增的科创板 / 北交所 / ETF 计数即使为 0 也打印：看日志的人需要确认
    「这次确实考虑了它们，只是没数据」，而不是「脚本忘了开」。

    `rejected` 是**尾部追加**的：老断言按前缀 / 子串匹配旧文本照样通过；
    只有 summary 里带这个键（`main` 与显式传参的 `summarize`）才打印，
    `summarize(parsed, n)` 的旧输出保持逐字节不变。
    """
    line = (f"沪市 {summary['sh']} 只 / 深市 {summary['sz']} 只 / "
            f"写入 {summary['written']} 只 / 跳过 {summary['skipped']} 条（缺代码或日期） / "
            f"科创板 {summary.get('star', 0)} 只 / 北交所 {summary.get('bj', 0)} 只 / "
            f"ETF {summary.get('etf', 0)} 只")
    if "rejected" in summary:
        line += f" / 拒绝 {summary['rejected']} 条"
    return line


# ── 抓取层：可注入，导入期不碰 akshare ──────────────────────────────────────

def _default_sh_fetch():
    """沪市全市场列表（akshare）。惰性导入：没装包的环境也能 import 本模块。"""
    import akshare
    return akshare.stock_info_sh_name_code(symbol="主板A股")


def _default_sz_fetch():
    """深市全市场列表（akshare）。同上，导入放在函数里。"""
    import akshare
    return akshare.stock_info_sz_name_code(symbol="A股列表")


def _default_star_fetch():
    """科创板全市场列表：列名与沪市相同，只是 symbol 不同。"""
    import akshare
    return akshare.stock_info_sh_name_code(symbol="科创板")


def _default_bj_fetch():
    """北交所全市场列表（akshare）。"""
    import akshare
    return akshare.stock_info_bj_name_code()


def _no_rows() -> list:
    """没有选中 / 抓不抓都无所谓的市场用这个假 fetcher：不发请求，也不算失败。"""
    return []


def fetch_rows(sh_fetch=None, sz_fetch=None, star_fetch=None, bj_fetch=None) -> dict:
    """抓取所选市场的**全市场**列表（每个市场一次请求，绝不逐只查）。

    参数是 fetcher（无参可调用，返回 DataFrame 或 list[dict]）。沪深传 None
    表示用真实 akshare；科创板 / 北交所传 None 表示**不发请求** —— 它们只在
    `--include-star` / `--include-bj` 时由 CLI 显式注入真实 fetcher，老调用方
    （只传 sh/sz）不会因为新增市场而意外触发网络。

    返回 `{"sh": [...], "sz": [...], "star": [...], "bj": [...], "errors": {...}}`。
    单个市场失败只记进 `errors`，不清空另一个：`--market sh` 时深市挂了，
    不该让整个同步失败 —— 是否算「全失败」由调用方按所选市场判断。
    """
    out: dict = {"sh": [], "sz": [], "star": [], "bj": [], "errors": {}}
    pairs = (
        ("sh", _default_sh_fetch if sh_fetch is None else sh_fetch),
        ("sz", _default_sz_fetch if sz_fetch is None else sz_fetch),
        ("star", _no_rows if star_fetch is None else star_fetch),
        ("bj", _no_rows if bj_fetch is None else bj_fetch),
    )
    for market, fetcher in pairs:
        try:
            out[market] = _as_rows(fetcher())
        except Exception as exc:            # noqa: BLE001 - 单市场失败不能拖垮另一个
            out["errors"][market] = f"{type(exc).__name__}: {exc}"
            logger.warning("%s 抓取失败：%s", MARKET_LABEL[market], exc)
    return out


def _compact_date(now=None) -> str:
    """akshare `end_date` 的写法（`YYYYMMDD`）；`now` 支持 date / datetime / 字符串。"""
    if isinstance(now, datetime):
        moment = now.date()
    elif isinstance(now, date):
        moment = now
    else:
        text = normalize_date(now) if now else ""
        if text:
            return text.replace("-", "")
        moment = date.today()
    return moment.strftime("%Y%m%d")


def _default_etf_hist_fetch(now=None):
    """ETF 日线抓取器（惰性 import akshare），返回「单参可调用」方便整体注入。

    为什么做成闭包：`fetch_etf_listing_dates` 的 `hist_fetch` 契约是单参
    `hist_fetch(code)`，而 akshare 的 `end_date` 需要「今天」这个第二变量。
    把日期在闭包里固定下来，测试注入的 fetcher 就永远只需要认 code。
    """
    end_date = _compact_date(now)

    def fetch(code):
        import akshare
        return akshare.fund_etf_hist_em(symbol=code, period="daily",
                                        start_date="19900101",
                                        end_date=end_date, adjust="")

    return fetch


def fetch_etf_listing_dates(codes, *, hist_fetch=None, workers=4,
                            now=None) -> dict[str, str]:
    """逐只抓 ETF 日线，取最早一天当上市日。

    参数：
    - `codes`：代码清单（列表或逗号分隔字符串）；非法 / 重复项自动去掉；
    - `hist_fetch`：单参可调用，默认惰性 import akshare 的
      `fund_etf_hist_em(symbol=code, period="daily", start_date="19900101",
      end_date=<今天>, adjust="")`；
    - `workers`：线程池大小（≤0 当 1；也不会超过代码只数）；
    - `now`：算 `end_date` 用的「今天」，测试可注入固定日期。

    返回 `ListingDates`（`dict[str, str]` 子类，`code → YYYY-MM-DD`，按输入
    代码顺序落键，与线程完成顺序无关）。单只抛异常 / 空表 / 没有日期列都只
    跳过并计数（`.failed` / `.empty` / `.skipped`），绝不让整批失败。
    """
    if isinstance(codes, str):
        codes = _parse_code_list(codes)

    wanted: list[str] = []
    seen: set[str] = set()
    for raw in codes or []:
        code = normalize_code(raw)
        if code and code not in seen:
            seen.add(code)
            wanted.append(code)

    result = ListingDates(requested=len(wanted))
    if not wanted:
        return result

    fetch = hist_fetch if hist_fetch is not None else _default_etf_hist_fetch(now)

    def one(code: str):
        """抓一只：返回 (code, 日期, 状态)；异常在内部消化。"""
        try:
            frame = fetch(code)
        except Exception as exc:            # noqa: BLE001 - 单只失败只计数
            logger.warning("ETF %s 上市日抓取失败：%s", code, exc)
            return code, "", "failed"
        days = []
        for row in _as_rows(frame):
            if not isinstance(row, Mapping):
                continue
            day = normalize_date(_cell(row, ETF_DATE_COLUMNS))
            if day:
                days.append(day)
        if not days:
            return code, "", "empty"
        return code, min(days), "ok"

    size = max(1, min(int(workers or 1), len(wanted)))
    found: dict[str, str] = {}
    counts = {"failed": 0, "empty": 0}
    with ThreadPoolExecutor(max_workers=size) as pool:
        futures = [pool.submit(one, code) for code in wanted]
        for future in as_completed(futures):
            try:
                code, day, status = future.result()
            except Exception:               # 池层异常也不能拖垮整批
                counts["failed"] += 1
                continue
            if status == "ok":
                found[code] = day
            else:
                counts[status] += 1

    result.failed = counts["failed"]
    result.empty = counts["empty"]
    for code in wanted:                     # 按输入顺序落键，与完成顺序无关
        if code in found:
            result[code] = found[code]
    return result


def etf_records(listing_dates) -> ParsedRows:
    """把 `{code: 上市日}` 构造成 `stock_meta` 记录（`market="etf"`）。

    只认代码前缀：逐条过 `instrument_kind.is_etf_code`，不是 ETF 的代码
    **不造记录**，只计入 `.non_etf`。这是真实事故的修复点 —— `--etf-from-file`
    里混进 600519 / 000001 时，旧实现会照单全收并写 `market="etf"`。

    ETF 没有名称来源（`fund_etf_hist_em` 只返回行情），`name` 留空串。
    `merge_meta` 对空串的处理是「不覆盖」，所以已有记录上的名称不会被擦掉。
    """
    out: list[dict] = []
    skipped = 0
    non_etf = 0
    for code, day in dict(listing_dates or {}).items():
        normalized_code = normalize_code(code)
        if not normalized_code:
            skipped += 1
            continue
        if not is_etf_code(normalized_code):
            non_etf += 1
            logger.warning("ETF 清单里的 %s 不是 ETF，跳过", normalized_code)
            continue
        normalized_date = normalize_date(day)
        if not normalized_date:
            skipped += 1
            continue
        out.append({"code": normalized_code, "name": "", "list_date": normalized_date,
                    "market": "etf", "source": SOURCES["etf"]})
    return ParsedRows(out, skipped=skipped, non_etf=non_etf)


# ── 存储层：get_db 惰性导入，测试直接 patch 掉 ──────────────────────────────

def _collection():
    """取 `stock_meta` 集合；Mongo 不可用返回 None。

    `from backend.db import get_db` 放在函数体内：本模块要能在没有 Mongo 配置、
    甚至没有 pymongo 的机器上被 import（测试、dry-run 都走这条路）。
    """
    from backend.db import get_db
    db = get_db()
    if db is None:
        return None
    return db[COLL]


def _now_str(now=None) -> str:
    """`updated_at` 的字符串形式（与 `bar_store` 保持同一格式）。"""
    moment = now or datetime.now()
    if isinstance(moment, str):
        return moment
    return moment.strftime("%Y-%m-%d %H:%M:%S")


def load_existing(coll=None) -> dict[str, dict]:
    """读回现有元数据：`{code: 文档}`。Mongo 不可用直接报错，不静默当空表。

    静默当空表会让每次运行都变成「全量 upsert」：`updated_at` 被整体刷新，
    也就看不出哪些记录真的更新过。
    """
    coll = coll if coll is not None else _collection()
    if coll is None:
        raise RuntimeError("Mongo 不可用：get_db() 返回 None")
    out: dict[str, dict] = {}
    for raw in coll.find({}):
        doc = dict(raw) if isinstance(raw, Mapping) else {}
        code = normalize_code(doc.get("_id") or doc.get("code"))
        if code:
            out[code] = doc
    return out


def write_meta(records, existing: dict[str, dict] | None = None, *,
               coll=None, batch_size: int = BATCH_SIZE, now=None) -> int:
    """把记录 upsert 进 `stock_meta`，返回真正产生写操作的文档数。

    - `_id` = code；`existing` 用来算差异，只有变化的字段（外加 `updated_at`）
      进 `$set`，因此内容没变的记录**一条 op 都不发**；
    - 每批 ≤ `batch_size`（默认 500）条，避免单次 bulk 过大；
    - Mongo 不可用 / bulk_write 抛错时异常向上抛，由 CLI 映射成退出码 1。
    """
    coll = coll if coll is not None else _collection()
    if coll is None:
        raise RuntimeError("Mongo 不可用：get_db() 返回 None")

    from pymongo import UpdateOne       # 惰性：测试与非 Mongo 环境都不需要它

    existing = existing or {}
    stamp = _now_str(now)
    ops = []
    for doc in records or []:
        if not isinstance(doc, Mapping):
            continue
        code = normalize_code(doc.get("code"))
        if not code:
            continue
        diff = changed_fields(existing.get(code), doc)
        if not diff:
            continue                    # 内容没变：不发 op，也不动 updated_at
        diff["updated_at"] = stamp
        ops.append(UpdateOne({"_id": code}, {"$set": diff}, upsert=True))

    if not ops:
        return 0
    size = max(int(batch_size or BATCH_SIZE), 1)
    for start in range(0, len(ops), size):
        coll.bulk_write(ops[start:start + size], ordered=False)
    return len(ops)


# ── 修复历史脏数据：market 与代码前缀不一致 ─────────────────────────────────

class MarketRepairs(list):
    """待修文档清单：本体是 `list[dict]`，额外挂 `skipped` 计数。

    每条形如 `{"_id": code, "code": code, "market": 前缀判定值,
    "market_before": 库里的旧值}`。`skipped` 是「代码归一化失败 / 前缀判不出
    `unknown`」的文档数：这些没有可信的目标值，修不了也不该瞎猜。
    """

    def __init__(self, rows=(), *, skipped: int = 0):
        super().__init__(rows)
        self.skipped = int(skipped)


def find_market_mismatches(existing) -> MarketRepairs:
    """挑出 `market` 与 `market_of(code)` 不一致的文档（只读，不改入参）。

    判定规则与 `merge_meta` 完全一致：目标值永远是代码前缀给出的规范市场；
    前缀判不出（`unknown`，B 股 / 9 开头等）的一律跳过并计数 —— 没有可信目标
    值时的「修复」等于编造。`market` 缺失也算不一致（会补上规范值）。
    """
    repairs: list[dict] = []
    skipped = 0
    for code, doc in (existing or {}).items():
        if not isinstance(doc, Mapping):
            skipped += 1
            continue
        key = normalize_code(doc.get("_id") or doc.get("code") or code)
        if not key:
            skipped += 1
            continue
        expected = market_of(key)
        if expected == "unknown":
            skipped += 1
            continue
        current = _text(doc.get("market")).lower()
        if current == expected:
            continue
        repairs.append({"_id": key, "code": key, "market": expected,
                        "market_before": current})
    return MarketRepairs(repairs, skipped=skipped)


def write_market_repairs(repairs, *, coll=None, batch_size: int = BATCH_SIZE,
                         now=None) -> int:
    """把待修文档的 `market` 回填进库，返回实际发出的写操作数。

    写入前再按 `market_of(code)` 复核一遍：`unknown` 的跳过，落库的值永远是
    前缀判定结果（调用方给的 `market` 只当提示）。只 `$set` `market` 与
    `updated_at`，不碰名称 / 日期 / 来源 —— 修复一条脏标签不该顺带改别的内容。
    """
    coll = coll if coll is not None else _collection()
    if coll is None:
        raise RuntimeError("Mongo 不可用：get_db() 返回 None")

    from pymongo import UpdateOne       # 惰性：与 write_meta 同一个理由

    stamp = _now_str(now)
    ops = []
    for item in repairs or []:
        if not isinstance(item, Mapping):
            continue
        code = normalize_code(item.get("_id") or item.get("code"))
        if not code:
            continue
        expected = market_of(code)
        if expected == "unknown":
            continue
        ops.append(UpdateOne({"_id": code},
                             {"$set": {"market": expected, "updated_at": stamp}}))

    if not ops:
        return 0
    size = max(int(batch_size or BATCH_SIZE), 1)
    for start in range(0, len(ops), size):
        coll.bulk_write(ops[start:start + size], ordered=False)
    return len(ops)


def repair_market(existing, *, apply: bool = False, coll=None,
                  batch_size: int = BATCH_SIZE, now=None) -> dict:
    """扫描 → 统计 →（可选）写库。返回 `{"pending","fixed","skipped"}`。

    `apply=False` 是默认语义：只算 `pending`，一个写操作都不发（`fixed` 恒 0）。
    `existing` 由调用方先 `load_existing()` 读回，测试可直接传假文档。
    """
    repairs = find_market_mismatches(existing)
    stats = {"pending": len(repairs), "fixed": 0, "skipped": repairs.skipped}
    if apply and repairs:
        stats["fixed"] = write_market_repairs(repairs, coll=coll,
                                              batch_size=batch_size, now=now)
    return stats


def repair_line(stats: dict) -> str:
    """一行修复统计：`修复 market：待修 N 条 / 已修 M 条 / 跳过 K 条`。"""
    return (f"修复 market：待修 {stats.get('pending', 0)} 条 / "
            f"已修 {stats.get('fixed', 0)} 条 / 跳过 {stats.get('skipped', 0)} 条")


def _print_repair_samples(repairs, limit: int = SAMPLE_SIZE) -> None:
    """打印前几条「旧值 → 新值」，让人一眼看出修的是什么（dry-run 的主要产出）。"""
    rows = list(repairs or [])
    if not rows:
        print("待修样例：（无）")
        return
    print(f"待修样例（前 {min(len(rows), limit)} 条，共 {len(rows)} 条）：")
    for item in rows[:limit]:
        before = item.get("market_before") or "（缺失）"
        print(f"  {item['code']} {before} → {item['market']}")


# ── CLI ─────────────────────────────────────────────────────────────────────

def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m backend.scripts.sync_stock_meta",
        description=("同步 A 股上市日期元数据（akshare 全市场列表 → Mongo stock_meta；"
                     "可选科创板 / 北交所 / ETF）。"),
        epilog=("示例：python -m backend.scripts.sync_stock_meta --dry-run --include-star "
                "--include-bj；--include-etf --etf-codes 510300,159915"),
    )
    parser.add_argument("--dry-run", action="store_true",
                        help="只抓取并解析，打印前 5 条与统计，不读写数据库")
    parser.add_argument("--json", default="", metavar="PATH",
                        help="把解析结果另存一份 JSON（UTF-8 无 BOM）")
    parser.add_argument("--market", choices=("sh", "sz", "all"), default=DEFAULT_MARKET,
                        help=f"抓哪个市场（默认 {DEFAULT_MARKET}）")
    parser.add_argument("--limit", type=int, default=0,
                        help="只保留前 N 条解析结果（0 = 全部，调试用）")
    parser.add_argument("--include-star", action="store_true",
                        help="同时同步科创板 688/689（默认关，不改既有行为）")
    parser.add_argument("--include-bj", action="store_true",
                        help="同时同步北交所（默认关，不改既有行为）")
    parser.add_argument("--include-etf", action="store_true",
                        help="同时同步 ETF 上市日（必须配 --etf-codes 或 --etf-from-file）")
    etf_list = parser.add_mutually_exclusive_group()
    etf_list.add_argument("--etf-codes", default="", metavar="CODES",
                          help="ETF 代码清单，逗号 / 空格分隔（配合 --include-etf）")
    etf_list.add_argument("--etf-from-file", default="", metavar="PATH",
                          help="从文件读 ETF 代码清单，每行一个（# 后为注释）（配合 --include-etf）")
    parser.add_argument("--repair-market", action="store_true",
                        help="扫描 stock_meta，按代码前缀回填错误的 market"
                             "（默认 dry-run，只打印待修条数与样例）")
    parser.add_argument("--apply", action="store_true",
                        help="配合 --repair-market 真正写库；单独使用是参数错误")
    return parser


def _read_code_file(path: str) -> list[str]:
    """逐行读 ETF 代码清单：`#` 之后是注释，空行 / 非法代码忽略。

    读文件失败直接抛 `OSError`，由 `main` 映射成退出码 2（参数问题）。
    """
    codes: list[str] = []
    seen: set[str] = set()
    with open(path, "r", encoding="utf-8") as fh:
        for line in fh:
            for code in _parse_code_list(line.split("#", 1)[0]):
                if code not in seen:
                    seen.add(code)
                    codes.append(code)
    return codes


def _fail(message: str) -> int:
    """致命错误统一走这里：写 stderr 并返回退出码 2。

    不用 `parser.error()`：它抛 `SystemExit`，`main()` 就没法「返回」退出码，
    而调用方（测试、调度器）要的是一个 int。
    """
    print(f"错误：{message}", file=sys.stderr)
    return 2


def _repair_cli(apply: bool = False) -> int:
    """`--repair-market` 的完整流程：只读库、不抓网络、不发 ETF 请求。

    默认 dry-run：只打印待修条数与样例，一个写操作都不发；`apply=True` 才
    `$set` 回填。`unknown`（前缀判不出）的文档跳过并计入统计。
    """
    try:
        existing = load_existing()
    except Exception as exc:         # noqa: BLE001 - 读库失败就是修复失败
        print(f"错误：读取 {COLL} 失败：{exc}", file=sys.stderr)
        return 1

    repairs = find_market_mismatches(existing)
    stats = {"pending": len(repairs), "fixed": 0, "skipped": repairs.skipped}
    if repairs:
        _print_repair_samples(repairs)
    if apply and repairs:
        try:
            stats["fixed"] = write_market_repairs(repairs)
        except Exception as exc:     # noqa: BLE001 - 写库异常 → 退出码 1
            print(f"错误：写入 {COLL} 失败：{exc}", file=sys.stderr)
            return 1

    print(repair_line(stats))
    if not repairs:
        print("没有需要修复的 market，未写库")
    elif not apply:
        print("dry-run：未写库（确认无误后加 --apply 真写）")
    else:
        print(f"已按代码前缀回填 {stats['fixed']} 条 market")
    return 0


def _write_json(path: str, parsed, summary: dict, market: str) -> int:
    """把解析结果写一份 JSON；没给路径就什么都不做。返回退出码。"""
    if not path:
        return 0
    rows = list(parsed or [])
    payload = {
        "generated_at": _now_str(),
        "market": market,
        "count": len(rows),
        "written": summary.get("written", 0),
        "skipped": summary.get("skipped", 0),
        "duplicates": summary.get("duplicates", 0),
        "star": summary.get("star", 0),
        "bj": summary.get("bj", 0),
        "etf": summary.get("etf", 0),
        "stocks": [dict(doc) for doc in rows],
    }
    try:
        with open(path, "w", encoding="utf-8", newline="\n") as fh:
            json.dump(payload, fh, ensure_ascii=False, indent=2)
            fh.write("\n")
    except OSError as exc:
        print(f"错误：写不了 --json {path}：{exc}", file=sys.stderr)
        return 1
    print(f"JSON 已写入 {path}")
    return 0


def _print_samples(parsed) -> None:
    """`--dry-run` 的「前 5 条」：代码 / 名称 / 上市日期 / 市场。"""
    rows = list(parsed or [])
    if not rows:
        print("前 5 条：（无）")
        return
    print(f"前 {min(len(rows), SAMPLE_SIZE)} 条（共 {len(rows)} 条）：")
    for doc in rows[:SAMPLE_SIZE]:
        print(f"  {doc.get('code')} {doc.get('name') or '-'} "
              f"{doc.get('list_date')} {doc.get('market')}")


def _print_summary(summary: dict) -> None:
    """统计行 + 重复代码提示（有重复才打）。"""
    print(stats_line(summary))
    if summary.get("duplicates"):
        print(f"重复代码 {summary['duplicates']} 条（同一代码以后者为准）")


def main(argv: list[str] | None = None) -> int:
    parser = _build_parser()
    try:
        args = parser.parse_args(argv)
    except SystemExit as exc:        # argparse 对非法参数固定 exit 2，这里转成返回值
        return int(exc.code or 0)

    logging.basicConfig(level=logging.INFO,
                        format="%(asctime)s %(levelname)s %(message)s")

    if args.limit < 0:
        return _fail("--limit 不能为负")

    # `--apply` 只能配合 `--repair-market`：单独用就是让人误以为「同步会写库」，
    # 属于参数错误（退出码 2），而不是静默忽略。
    if args.apply and not args.repair_market:
        return _fail("--apply 只能配合 --repair-market 使用")
    if args.repair_market:
        # 修复路径只读库 + 可选写库：不抓行情、不读 ETF 清单、不看 --market。
        # `--dry-run` 优先：同时给 `--apply --dry-run` 也只打印。
        return _repair_cli(apply=bool(args.apply and not args.dry_run))

    # ETF 清单先解析：文件读不了属于参数错误，应在抓取 / 读写库之前退出。
    etf_codes: list[str] = []
    if args.include_etf:
        if args.etf_from_file:
            try:
                etf_codes = _read_code_file(args.etf_from_file)
            except OSError as exc:
                return _fail(f"读不了 --etf-from-file {args.etf_from_file}：{exc}")
        else:
            etf_codes = _parse_code_list(args.etf_codes)
        # 抓取前先按前缀过滤：清单里混进个股是真实事故的成因，既不该为它们发
        # 逐只日线请求，也不该让它们进入 `etf_records`。全被挡掉只是「没有 ETF
        # 可写」，不是错误 —— 不抓、不写、退出码仍是 0。
        candidates = list(etf_codes)
        etf_codes = [code for code in candidates if is_etf_code(code)]
        dropped = len(candidates) - len(etf_codes)
        if dropped:
            logger.warning("ETF 清单跳过非 ETF %d 只", dropped)
            print(f"ETF 清单跳过非 ETF {dropped} 只")
        if not etf_codes:
            if candidates:
                print(f"ETF 清单里的 {len(candidates)} 个代码都不是 ETF，"
                      "本次不抓 ETF、不写 ETF 记录")
            else:
                print("[warn] --include-etf 需要 --etf-codes/--etf-from-file",
                      file=sys.stderr)

    markets = ["sh", "sz"] if args.market == "all" else [args.market]
    if args.include_star:
        markets.append("star")
    if args.include_bj:
        markets.append("bj")

    fetched = fetch_rows(
        sh_fetch=_default_sh_fetch if "sh" in markets else _no_rows,
        sz_fetch=_default_sz_fetch if "sz" in markets else _no_rows,
        star_fetch=_default_star_fetch if "star" in markets else _no_rows,
        bj_fetch=_default_bj_fetch if "bj" in markets else _no_rows,
    )

    errors = fetched.get("errors") or {}
    failed = [m for m in markets if errors.get(m)]
    if markets and len(failed) == len(markets):
        detail = "；".join(f"{MARKET_LABEL[m]} {errors[m]}" for m in markets)
        return _fail(f"抓取失败：{detail}")

    parsed = ParsedRows()
    for market in markets:
        if errors.get(market):
            logger.warning("%s 抓取失败，本次跳过", MARKET_LABEL[market])
            continue
        chunk = parse_rows(fetched.get(market) or [], market)
        parsed.extend(chunk)        # 计数由 ParsedRows.extend 一并累加

    if args.include_etf and etf_codes:
        try:
            listing = fetch_etf_listing_dates(etf_codes)
        except Exception as exc:     # noqa: BLE001 - ETF 是附加数据，失败不拖垮主流程
            logger.warning("ETF 上市日抓取失败，本次跳过：%s", exc)
            listing = None
        if listing is not None:
            if listing:
                parsed.extend(etf_records(listing))
            skipped_etf = getattr(listing, "skipped", 0) or 0
            if len(listing) or skipped_etf:
                logger.info("ETF 上市日：成功 %d 只 / 跳过 %d 只",
                            len(listing), skipped_etf)

    parsed = parsed.truncated(args.limit)

    if args.dry_run:
        _print_samples(parsed)
        # 显式传 rejected=0：CLI 统计行永远带「拒绝 N 条」，而库函数
        # `summarize(parsed, n)` 的旧契约（键不出现）保持不变。
        summary = summarize(parsed, 0, rejected=0)
        _print_summary(summary)
        logger.info("dry-run：已抓取解析，未读写数据库")
        return _write_json(args.json, parsed, summary, args.market)

    try:
        existing = load_existing()
        merged = merge_meta(existing, parsed)
    except Exception as exc:         # noqa: BLE001 - 读库失败就是写路径失败
        print(f"错误：读取 {COLL} 失败：{exc}", file=sys.stderr)
        return 1

    # 同一代码可能同时来自多个市场（科创板 / 沪市列表重名、ETF 与个股撞码）：
    # 写库按 code 去重，避免同一批 bulk_write 里出现重复 `_id`。
    records: list[dict] = []
    seen_codes: set[str] = set()
    for doc in parsed:
        code = doc.get("code") if isinstance(doc, Mapping) else None
        if code in merged and code not in seen_codes:
            seen_codes.add(code)
            records.append(merged[code])
    try:
        written = write_meta(records, existing=existing)
    except Exception as exc:         # noqa: BLE001 - 写库异常 → 退出码 1
        print(f"错误：写入 {COLL} 失败：{exc}", file=sys.stderr)
        return 1

    summary = summarize(parsed, written,
                        rejected=getattr(merged, "rejected", 0))
    _print_summary(summary)
    if written == 0 and summary["total"]:
        print("元数据无变化，未产生写入")
    return _write_json(args.json, parsed, summary, args.market)


if __name__ == "__main__":
    sys.exit(main())
