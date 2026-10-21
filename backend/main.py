"""FastAPI 应用入口。"""
import logging
import os
import threading
from contextlib import asynccontextmanager

from fastapi import FastAPI, Response, WebSocket, WebSocketDisconnect
from fastapi.middleware.cors import CORSMiddleware

from backend import health, storage, ws as wsm
from backend.api.routes import router
from backend.api.scheduler_routes import router as scheduler_router
from backend.config import get_config
from backend import scheduler

logging.basicConfig(
    level=os.getenv("LOG_LEVEL", "INFO"),
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
from backend import logging_setup        # noqa: E402  (必须在 basicConfig 之后)

logging_setup.configure("api")
logger = logging.getLogger(__name__)


def _load_api_keys_from_mongo():
    """从 MongoDB 加载已保存的 API key，覆盖到环境变量。"""
    try:
        from backend.db import get_db
        import os
        db = get_db()
        if db is None:
            return
        doc = db["api_keys"].find_one({}, {"_id": 0})
        if not doc:
            return
        env_map = {
            "deepseek":    "DEEPSEEK_API_KEY",
            "kimi":        "MOONSHOT_API_KEY",
            "minimax":     "MINIMAX_API_KEY",
            "qwen":        "DASHSCOPE_API_KEY",
            "siliconflow": "SILICONFLOW_API_KEY",
            "openrouter":  "OPENROUTER_API_KEY",
            "openai":      "OPENAI_API_KEY",
            "anthropic":   "ANTHROPIC_API_KEY",
            "opencode":    "OPENCODE_API_KEY",
        }
        for provider, key in doc.items():
            env_key = env_map.get(provider)
            if env_key and key:
                os.environ[env_key] = key
        logger.info(f"已从 MongoDB 加载 {len(doc)} 个 API Key")
    except Exception as e:
        logger.warning(f"加载 API Key 失败: {e}")


def _warm_trade_calendar():
    """后台装载交易日历。trade_cal 限 1 次/小时，撞上限额不算错误，
    模块内部会隔一小时自己重试。"""
    try:
        from backend.engine.trade_calendar import status
        s = status()
        if s.get("available"):
            logger.info("交易日历已就绪：%d 个开市日（%s ~ %s）",
                        s["days"], s["start"], s["end"])
        else:
            logger.info("交易日历暂不可用，节假日判断退回「周一到周五」")
    except Exception as e:
        logger.warning("交易日历装载异常: %s", e)


@asynccontextmanager
async def lifespan(app: FastAPI):
    logger.info("初始化数据库...")
    storage.init_db()
    cfg = get_config()
    storage.init_account(cfg["account"]["initial_cash"])
    # 环境与存储目标守卫（规格书 §8.2）：生产误连测试实例必须立刻可见，
    # 而不是等数据写错地方才发现。
    try:
        from backend import environment
        env = environment.current_env()
        problems = environment.environment_violations()
        environment.record_target("api")
        if problems:
            logger.error("环境配置违规（readiness 将失败）: %s", "；".join(problems))
        else:
            target = environment.mongo_summary()
            logger.info("运行环境=%s，MongoDB 目标=%s:%s/%s",
                        env, target["host"], target["port"], target["database"])
    except Exception as e:
        logger.warning("环境守卫初始化失败: %s", e)
    _load_api_keys_from_mongo()
    from backend.engine.analysis_logger import mark_stale_runs
    mark_stale_runs()   # 上个进程遗留的 running 日志运行标记为已中断
    # BaoStock 登录慢（30~150s），后台预热+保活，避免拖慢首次选股/分析
    from backend.engine.baostock_session import start_keepalive
    start_keepalive()
    # 交易日历：静态数据，后台装载一次。没有它就只能按周一到周五判断，
    # 节假日会照常跑盘前分析、白烧 LLM token
    threading.Thread(target=_warm_trade_calendar, name="trade-calendar",
                     daemon=True).start()
    logger.info("启动调度器...")
    # 生产模式用独立 quant-scheduler 容器持有调度领导权；API 容器默认不注册任务，
    # 否则多 worker / 重启都会重复注册（规格书 §6.1）。
    #
    # 2026-10-21：老的 APScheduler 写法（scheduler.start）已删除 —— 它把 sim / real
    # 排在同一分钟、时刻读的是 config.yaml 里过时的 08:45，会和 backend/scheduler_service
    # 的任务注册表形成两套调度。调度进程请用 `python -m backend.scheduler_service`。
    if scheduler.enabled():
        logger.warning(
            "SCHEDULER_ENABLED=true，但本进程不再注册任务；"
            "调度请用 `python -m backend.scheduler_service`（quant-scheduler 容器即如此）"
        )
    else:
        logger.info("SCHEDULER_ENABLED=false，本进程不启动调度器（由 quant-scheduler 负责）")
    # API 目标记录必须**周期刷新**，不能只在启动时写一次。
    # 记录时效默认 900s，而 scheduler 每 30s 刷自己那份；
    # 若 API 只写一次，约 15 分钟后 api 记录必然过期，
    # target_consistency 就退化成「只有 scheduler」，一致性检查形同虚设
    # （真实生产事故：部署 15 分钟后 readiness 的双容器比对静默失效）。
    _target_refresh_stop = threading.Event()

    def _target_refresh_loop():
        from backend import environment
        interval = max(30, int(os.getenv("TARGET_RECORD_REFRESH_SECONDS", "300")))
        while not _target_refresh_stop.wait(interval):
            try:
                environment.refresh_target_record("api")
            except Exception:
                logger.debug("刷新 API 目标指纹失败（不影响运行）")

    threading.Thread(target=_target_refresh_loop, name="target-refresh",
                     daemon=True).start()
    try:
        yield
    finally:
        _target_refresh_stop.set()
    if scheduler.enabled():
        logger.info("关闭调度器（本进程不持有调度实例，空操作）")
        scheduler.stop()


app = FastAPI(title="Quant Trader", version="1.0.0", lifespan=lifespan)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)

app.include_router(router, prefix="/api")
app.include_router(scheduler_router, prefix="/api")


@app.websocket("/ws")
async def websocket_endpoint(websocket: WebSocket):
    await wsm.connect(websocket)
    try:
        while True:
            await websocket.receive_text()
    except WebSocketDisconnect:
        wsm.disconnect(websocket)


@app.get("/")
async def root():
    return {"status": "ok", "service": "quant-trader"}


# ── 健康检查（P0-3）────────────────────────────────────────────────────────
# 原来的健康检查只请求 `/`，进程活着就报 healthy —— 数据库全挂了它还是绿的。

@app.get("/health/live")
async def health_live():
    """进程存活探针：不访问任何外部依赖，永远只反映进程本身。"""
    return {"status": "ok", "service": "quant-trader"}


@app.get("/health/ready")
async def health_ready(response: Response):
    """就绪探针：逐项检查配置、SQLite、MySQL、MongoDB、AkShare。

    关键依赖（配置/SQLite/MySQL）故障 → 503，让编排器停止转发流量；
    非关键依赖（MongoDB/AkShare）故障 → 200 但 status=degraded。
    响应只含脱敏后的状态与耗时，不含连接串、用户名、密码、Token。
    """
    report = health.check_all()
    if report["status"] == "unavailable":
        response.status_code = 503
    return report


@app.get("/health")
async def health_alias(response: Response):
    """兼容旧调用：等价于 /health/ready。"""
    return await health_ready(response)
