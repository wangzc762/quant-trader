"""统一脱敏工具（规格书 §10.1 / §7.2 / §9.4）。

错误信息、审计记录、告警、任务摘要里都可能夹带凭据。脱敏规则分散在
多个模块里会漂移 —— 曾经就出现过 `mongo://user:pw@host` 这种简写
绕过了只匹配 `mongodb://` 的规则。因此统一到这里，只有一份实现。
"""
import re

# 顺序有意义：
# 1) 任意 scheme://user:pass@host —— 先处理「值本身敏感」的连接串；
# 2) 已知数据库 scheme（含无凭据形式）；
# 3) Authorization 头；
# 4) key=value 形式（放最后，否则会把 Bearer xxx 误伤成 Bearer xxx=***）。
_PATTERNS = (
    re.compile(r"(?i)\b[a-z][a-z0-9+.\-]*://[^\s\"']*:[^\s\"']*@[^\s\"']+"),
    re.compile(r"(?i)\b(mongodb(?:\+srv)?|mongo|mysql|mariadb|redis|rediss|"
               r"postgres(?:ql)?|amqp|kafka|clickhouse|mssql)://[^\s\"']+"),
    re.compile(r"(?i)\b(Bearer|Basic|Token)\s+[A-Za-z0-9._\-+/=]{8,}"),
    re.compile(r"(?i)\b(password|passwd|pwd|token|secret|api[_-]?key|"
               r"access[_-]?key|private[_-]?key|credential)\b\s*[=:]\s*\S+"),
)


def redact(text, max_length: int = 2000) -> str:
    """抹掉文本里可能夹带的凭据，并截断到安全长度。"""
    out = str(text or "")
    out = _PATTERNS[0].sub("***", out)
    out = _PATTERNS[1].sub("***", out)
    out = _PATTERNS[2].sub(lambda m: m.group(1) + " ***", out)
    out = _PATTERNS[3].sub(lambda m: m.group(1) + "=***", out)
    return out[:max_length] if max_length else out


def scrub_for_log(text, max_length: int = 300) -> str:
    """日志/健康响应用的短脱敏。"""
    return redact(text, max_length=max_length)


def contains_secret(text) -> bool:
    """文本里是否仍可能含凭据（用于输出前的自检门）。"""
    out = str(text or "")
    if _PATTERNS[0].search(out) or _PATTERNS[1].search(out):
        return True
    for marker in ("mongodb://", "mysql://", "Bearer ", "password=",
                   "passwd=", "api_key=", "secret="):
        if marker in out:
            return True
    return False
