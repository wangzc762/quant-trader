"""日报段落顺序断言：不要用「末尾第 N 行」指认段落。

``backend.job_defs._daily_report_text`` 是一条还在长个子的流水线：

    标题 → 抬头（净值成熟度）→ 事实 → 新闻 → 预算 → 体检 → 为什么没买 →
    影子 → 执行层

过去三轮，每加一条旁路（audit / shadow / no_trade / maturity）都会让
``lines[-1] == ...``、``lines[-2] == ...``、``text.endswith(...)`` 这类位置
断言变红 —— 而且往往只在容器里红：本机算不出某些旁路、刚好是空串，容器里
却多出一行，把「倒数第二行」挤成了「倒数第三行」。

位置断言真正想说的是「A 段在 B 段之前」，而不是「A 是倒数第二行」。所以这里
只提供「按前缀定位 + 相对顺序」两种断言：以后新增一段旁路，只要原有段落的
相对顺序没变，测试就仍然是绿的；而「某段根本没生成」和「顺序反了」依然会红
—— :func:`index_of` 找不到就抛 ``AssertionError``。

本模块不是测试模块（文件名不以 ``test_`` 开头），``test_suite_integrity`` 不会
把它算进套件规模，也不会去收集里面的类。
"""


def index_of(lines, prefix: str) -> int:
    """返回第一个以 ``prefix`` 开头的行的下标；一行都没有就抛 ``AssertionError``。

    用前缀而不是全等：日报行常带动态数字（「近7天 可执行2天」「篮子-1.09%」），
    调用方只需要指认「这是体检那一段」。要钉住整行内容时另外用 ``assertIn``。
    """
    for i, line in enumerate(lines):
        if str(line).startswith(prefix):
            return i
    raise AssertionError(f"没有以 {prefix!r} 开头的行：{lines!r}")


def assert_has(lines, prefix: str) -> int:
    """断言存在以 ``prefix`` 开头的行，返回它的下标（找不到即失败）。"""
    return index_of(lines, prefix)


def assert_before(case, lines, first_prefix: str, second_prefix: str,
                  msg=None) -> None:
    """断言两段都存在，且 ``first_prefix`` 段排在 ``second_prefix`` 段之前。

    Args:
        case: ``unittest.TestCase`` 实例（提供 ``assertLess``）。
        lines: 正文按行切开的列表（``text.splitlines()``）。
        first_prefix: 应当靠前的那一段的行前缀。
        second_prefix: 应当靠后的那一段的行前缀。
        msg: 可选失败信息；默认会带上两段前缀与整份正文，便于定位。
    """
    first = index_of(lines, first_prefix)
    second = index_of(lines, second_prefix)
    case.assertLess(
        first, second,
        msg or f"{first_prefix!r} 应在 {second_prefix!r} 之前：{lines!r}")
