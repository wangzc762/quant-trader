"""测试包：导入时切断一切**真实外发副作用**。

为什么必须放在这里
------------------
套件本身不保证 hermetic，历史上已经真的漏出去过：

1. `backend/alerts.py` 的 `_sender` 默认就是 `_send_email`（真 SMTP），而
   `alerts.emit()` 在上升沿会真的发信。只要某个用例忘了打桩，跑一次测试就会
   给用户发一封告警邮件（例如 `screener` 的「选股零候选」告警）。
2. `backend/engine/screener.run_screening()` 默认 `save=True`，而「零候选也要
   落库」的修复让以前「什么都没写」的路径开始写文档 —— 忘了打桩的用例会把
   夹具文档写进生产 `screening_results`。

`unittest discover` 会先导入本包，所以这里打的桩在整个测试进程里长期有效：
`alerts.reset_state()` 只清告警状态，不会把 `_sender` 换回真发送函数。
用例里显式 `set_sender(...)` / `patch.object(email_sender, "_smtp_send")`
仍然照常生效 —— 本桩只保证「忘了打桩时不会打到真实通道」。

已知限制：这里只拦邮件通道与「顺带写的遥测/状态文件」（市场宽度、看门狗状态、
调度台账路径）。**Mongo/MySQL 的业务写入不拦**，涉及落库的用例必须自己打桩
（见 `test_screening_alloc.py::TaskTruthTest` 对 `_insert_screening_doc` 的处理）。
"""
import atexit
import os
import tempfile

# 显式标记，便于在测试里断言「当前处于禁止外发模式」
os.environ.setdefault("QUANT_TEST_NO_OUTBOUND_EMAIL", "1")

# 日志文件别写进仓库：测试会导入 backend.main，那里会挂文件 handler。
os.environ.setdefault(
    "APP_LOG_DIR", os.path.join(tempfile.gettempdir(), "quant-trader-test-logs"))

# 看门狗的「最近一次检查」状态文件同样要挪走：用例会构造任意日期（例如周末
# 2026-10-24）的快照，写进 data/ 之后，人肉排查时会看到一个未来时间的检查记录。
os.environ.setdefault(
    "WATCHDOG_STATE_PATH",
    os.path.join(tempfile.gettempdir(), "quant-trader-test-watchdog.json"))

# 调度台账（SQLite）默认落 data/scheduler.sqlite3。个别用例已在 setUp 里改
# 环境变量并 reload 模块，但漏掉的用例会直接写生产台账。统一指到临时目录，
# 靠 reload 生效的那些用例仍然按自己的路径工作。
os.environ.setdefault(
    "SCHEDULER_DB_PATH",
    os.path.join(tempfile.gettempdir(), "quant-trader-test-scheduler.sqlite3"))

# 目标指纹文件（data/runtime_target.json）：有测试会起 API 的 lifespan，
# 那里 `record_target("api")` 写的就是这个文件，而测试进程的库名被下面切成
# `quant_trader_test`。2026-11-02 实测：在 quant-scheduler 容器里跑一次全量，
# 生产 backend 的 readiness 立刻变成 503（api 指纹=quant_trader_test、
# scheduler 指纹=quant_trader，「连接了不同的存储目标」）。
os.environ.setdefault(
    "TARGET_RECORD_PATH",
    os.path.join(tempfile.gettempdir(), "quant-trader-test-runtime-target.json"))

# 行情/台账 SQLite 库（`backend/storage.py` 的 DB_PATH）同样是 import 期常量。
# 忘了打桩的用例 `from backend import storage` 后直接 `save_signal()` /
# `get_conn()`，写的就是生产 data/quant.db —— 2026-11-19 在生产库里发现被测试
# 顺手 ALTER 加出来的列，是同一类事故。本包 `__init__` 在 `unittest discover`
# 导入第一个测试模块之前执行，那时 `backend.storage` 还没被导入，所以 DB_PATH
# 从第一次 import 起就指向临时库，不需要 reload 也生效。少数用例自己
# `patch.dict` + `importlib.reload(st)` 的照旧按自己的路径工作（优先级更高）。
#
# 那个库文件用**本进程专属**的名字（带 pid）：SQLite 文件会在 /tmp 里跨进程
# 存活，共用同一个路径时，两个进程会互相删对方的库 —— 2026-11-24 实测：全量
# 套件跑到 `test_db_isolation` 时库文件被**并发**跑的时钟体检子进程删掉（那个
# 子进程 import 本包时会删同名文件），报 `no such table: signals`，看着像产品
# bug，其实是我自己同时跑了两套测试。
# 带 pid 之后：每个进程从空库开始（「空库」类断言不会随跑过几次而涨落，也不需要
# 预先删除），也不会彼此踩踏；进程正常退出时顺手删掉自己的几个文件。
if not os.environ.get("QUANT_DB_PATH"):
    _test_db_path = os.path.join(
        tempfile.gettempdir(), f"quant-trader-test-{os.getpid()}.db")
    os.environ.setdefault("QUANT_DB_PATH", _test_db_path)

    def _cleanup_test_db() -> None:
        for _suffix in ("", "-wal", "-shm", "-journal"):
            try:
                os.remove(_test_db_path + _suffix)
            except OSError:
                pass

    atexit.register(_cleanup_test_db)



def _noop_send(*_args, **_kwargs) -> bool:
    """替代真实发送：一律返回成功，不做任何网络动作。"""
    return True


def _install_no_outbound_guard() -> None:
    # 导入失败不能反过来弄坏测试收集（例如本地没装 langchain_openai）。
    try:
        from backend import alerts as alerts_mod
        from backend.engine import email_sender as email_sender_mod
    except Exception:  # pragma: no cover - 环境缺依赖时静默降级
        return

    # 1) 邮件底层：直连与 IPv4 兜底两条路都改成空实现
    email_sender_mod._smtp_send = _noop_send
    fallback = getattr(email_sender_mod, "_smtp_send_ipv4_fallback", None)
    if fallback is not None:
        email_sender_mod._smtp_send_ipv4_fallback = _noop_send

    # 2) 告警通道：默认发送函数与默认 _sender 都指向空实现，
    #    这样 `set_sender(None)`「恢复默认」也不会发信。
    alerts_mod._send_email = _noop_send
    alerts_mod._sender = _noop_send

    # 3) 选股顺带写的「市场宽度」：`run_screening()` 里直接写 Mongo
    #    `market_meta._id="breadth"`，而大盘择时会读它。夹具行情（3 只全涨）
    #    会写成 100% 并影响真实的 regime 判断。
    try:
        from backend.engine import screener as screener_mod
        # 留一份原始实现：少数用例需要验证它自己的行为（如样本门槛）。
        screener_mod._record_breadth_original = screener_mod._record_breadth
        screener_mod._record_breadth = lambda *_a, **_k: None
    except Exception:  # pragma: no cover - 环境缺依赖时静默降级
        pass


def _install_mongo_guard() -> None:
    """测试默认读写的是**测试库**，不是生产库。

    2026-10-27 实测：套件跑一次就会往生产 Mongo 写东西 —— `test_stage_visibility`
    里 `ingest_day("2026-10-20")` 只打了 `_fetch_day`/`metrics_store.save` 的桩，
    没拦 `_record_suspend_fetch`，于是把 `market_meta.suspend_fetch.date` 改成
    10-20；`relevant_codes` 的单测把基线覆盖成夹具里的 2 只；`news_store.save`
    的单测往 `news_items` 塞了一条标题为「T」的假新闻。生产上这些都会被当真。

    这些单测本身需要一个真 Mongo 来验证读写，所以不能简单地返回 None（会把
    30+ 个存储层用例打挂）。改成把整个测试进程的库名切成 `quant_trader_test`：
    读写都落在同一个隔离库里，生产 `quant_trader` 一点都碰不到。
    """
    os.environ["MONGODB_DATABASE"] = "quant_trader_test"


_install_no_outbound_guard()
_install_mongo_guard()
