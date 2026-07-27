"""FastAPI 应用入口。"""
import logging
import os
from contextlib import asynccontextmanager

from fastapi import FastAPI, WebSocket, WebSocketDisconnect
from fastapi.middleware.cors import CORSMiddleware

from backend import storage, ws as wsm
from backend.api.routes import router
from backend.config import get_config
from backend import scheduler

logging.basicConfig(
    level=os.getenv("LOG_LEVEL", "INFO"),
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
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
        }
        for provider, key in doc.items():
            env_key = env_map.get(provider)
            if env_key and key:
                os.environ[env_key] = key
        logger.info(f"已从 MongoDB 加载 {len(doc)} 个 API Key")
    except Exception as e:
        logger.warning(f"加载 API Key 失败: {e}")


@asynccontextmanager
async def lifespan(app: FastAPI):
    logger.info("初始化数据库...")
    storage.init_db()
    cfg = get_config()
    storage.init_account(cfg["account"]["initial_cash"])
    _load_api_keys_from_mongo()
    from backend.engine.analysis_logger import mark_stale_runs
    mark_stale_runs()   # 上个进程遗留的 running 日志运行标记为已中断
    # BaoStock 登录慢（30~150s），后台预热+保活，避免拖慢首次选股/分析
    from backend.engine.baostock_session import start_keepalive
    start_keepalive()
    logger.info("启动调度器...")
    scheduler.start()
    yield
    logger.info("关闭调度器...")
    scheduler.stop()


app = FastAPI(title="Quant Trader", version="1.0.0", lifespan=lifespan)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)

app.include_router(router, prefix="/api")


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
