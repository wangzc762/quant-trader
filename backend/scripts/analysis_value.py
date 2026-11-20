"""分析层信号的信息量：分层收益 / 基准超额 / 同日 rank IC / 置信度分位。

结论只落在 SQLite 的 ``signals`` 表（Mongo 里没有 action/confidence），所以这个
脚本直接只读打开 ``backend.storage.DB_PATH``（可用 ``QUANT_DB_PATH`` 覆盖），把
``mode='real'`` 的买入/持有/卖出记录当成观测，再用 ``bar_store.load_bars`` 的
日线算未来收益。

K 线默认读 **冻结快照** ``daily_bars_frozen``（42.2 用的就是它；线上
``daily_bars`` 在 42.2 之后又补过数据，读数会变）。需要看活库时设
``QUANT_BARS_COLLECTION=daily_bars``。

口径（与第 42 轮 42.2 的测量脚本一致，复现 A/B/C/D 数字）：

* 入场 = 信号当日收盘，出场 = **个股自身日线序列**里其后第 n 个交易日收盘；
  持有期还没走完 / 停牌缺价一律记 ``None``，不拿更晚的价格凑数。
* 基准超额 = 个股收益 − 基准（默认 ``IDX000300``）自身序列同日的 n 日收益；
  基准缺 K 线时只跳过超额，分层收益和 IC 照算。
* 同日横截面 rank IC：每个信号日一个截面，置信度 / 动作序数 / 分数
  （``candidate_score``）与未来收益做 Spearman；单日少于
  ``MIN_CROSS_SECTION``（5）条不参与。动作序数按用户约定
  ``买入=2 / 持有=1 / 卖出=0``（Spearman 对仿射变换不变）。分数只接受有限
  数字：缺列 / NULL / 脏值的行只从分数这一列剔除，不影响置信度与动作两列；
  三个变量都没有有定义的 IC 时（例如没有截面）JSON 不追加 ``score`` 键，
  保持旧结构，文本表则固定三行（分数行显示 ``n/a``）。
* 置信度分位：``<0.50`` / ``0.50-0.60`` / ``0.60-0.70`` / ``>=0.70``；先减去
  当日全部有效观测的均值（demean），再看组均值和胜率（demeaned > 0）。
* **不按 (day, code) 去重**：一天内可能对同一标的做多次分析（盘前/盘中），
  42.2 的 n=19/222/33 就是行数；这里保持同一口径，避免悄悄换掉基线。

按 ``analysis_kind`` 分组（``--by-kind``，默认关闭）：

* 桶固定 ``deep`` / ``fast`` / ``unknown``，按这个顺序输出；每个观测只进一个
  桶，所以三桶 ``n`` 之和恒等于 ``rows``。
* 归一规则（``normalise_kind``）：``deep`` / ``fast`` 不区分大小写、允许首尾
  空白（``Deep`` / ``DEEP`` / ``" fast "`` 都归一成规范小写值）；``signals``
  表**没有** ``analysis_kind`` 列、值为 ``NULL`` / 空串 / 其它任何取值
  （包括 ``unknown`` 本身）一律记 ``unknown``。缺列不是错误，加列之前的历史
  行就全落在 ``unknown``。
* **选择偏差**：深析名额现在只给当天评分最高的 1 只，``deep`` 组天然偏高
  分、``fast`` / ``unknown`` 组偏低分，两组的均值不能直接比较；文本报表里
  固定打一行提示，JSON 的 ``kinds.note`` 也带同一句话。

动作稳定性（``--stability``，默认关闭）：把同一 ``code`` 的信号按 ``day``
升序排成动作序列（同一天多条按读入顺序，即 SQL 的 ``created_at, id``），定义
写死如下：

* ``flips`` = **相邻两项动作不同**的次数，只看线性相邻对，不把序列首尾接成
  环；
* ``runs`` = 连续同向段数，等价于非空序列的 ``flips + 1``（空序列为 0）；
* ``mean_run`` = 总信号数 / 总段数，先跨 ``code`` 汇总再相除（不是「每个
  code 的均值再平均」）；空序列给 ``None``。

参考序列 ``A,A,B,B,B``：``flips=1``（只有 A→B 这一处）、``runs=2``、
``mean_run=2.5``。注意非空序列恒有 ``flips = runs - 1``，所以「2 段 + 2 次
切换」不可能同时成立；只有把首尾相接当环数才会得到 2，本工具不做环形计数。
稳定性只取决于动作和日期，与 K 线是否取到、horizon 是多少无关，所以整份报告
只算一次，不按 horizon 重复。

按结论来源分组（``--by-source``，默认关闭）：

* 来源优先读 ``signals.decision_source`` 列（``model`` / ``rule_upgrade`` /
  ``rule_floor``）。**逐行**判断：这一行**没写**（缺列 / NULL / 空串或纯空白）
  才回退到 ``reasoning`` 文本推断：含 ``［自动升级］``（中文全角方括号）记
  ``rule_upgrade(推断)``，其余一律 ``model(推断)``。``［自动降级］`` /
  ``评分不足`` 这类降级文案**不猜** ``rule_floor`` —— 降级不止一种来源，
  猜错比留白更糟；组名带 ``(推断)`` 就是让人一眼看出这组不是列里读出来的。
  列里写了**非空但认不出**的值（如 ``加仓``、``manual``、字面量 ``unknown``）
  记 ``unknown``，同样不回退推断 ——「写了但看不懂」和「没有写」是两回事，
  混在一起会掩盖数据问题。
* 为什么逐行而不是整表：历史行永远不会有真实的 ``decision_source``（不回填，
  没有依据）。整表口径下，只要新行开始写这一列，同表的 NULL 行就集体记
  ``unknown`` —— 等于「字段开始写入的那天，既往数据全部作废」，且不可逆。
  逐行口径下新旧行各按各的来，列口径组、``(推断)`` 组和 ``unknown`` 组可以
  同时出现。
* 每组 ``n`` 是**信号行数**（不看 K 线），各组之和恒等于 ``rows``；文本块
  放在 ``--by-kind`` / ``--stability`` 之后，每行形如
  ``model  12 条 5 日 +1.02% 胜率 33.3%``（条 = 该 horizon 的有效观测数）。
* 每组所有周期行之后追加一行分数分布（分数取 ``signals.candidate_score``）：
  ``分数 均值 0.6394 中位 0.6398（n=27，缺 0）``。分数只认真正的数字，
  ``bool`` / ``None`` / NaN / inf / 字符串都算「缺」。**只有至少一个组读到有效
  分数时**才追加这些行；整列缺失或整列 NULL 时这一段完全不出现，输出与旧版
  逐字节一致（老库不许被这段改动）。
* 小样本提示：组内所有周期 ``observations`` 的最小值（没有周期算 0）小于
  ``SMALL_SAMPLE_MIN``（20）时，在该组的分数行末尾追加
  ``｜样本不足（<20），不作结论``；该组一个有效分数都没有时单独补一行
  ``组名  样本不足（<20），不作结论``。提示按组只出现一次，不按周期重复——
  目的是拦住「n=3 也敢下结论」的读法。

按模型原始判断分组（``--by-raw-action``，默认关闭）：

* 分组键优先读 ``signals.raw_action`` 列 —— 规则改写**之前**模型给的动作；
  NULL / 空串（历史行、刚补列）时按 ``reasoning`` 文本反推，组名带
  ``(推断)``：含 ``［自动升级］`` 且含 ``原结论「持有」`` → ``持有(推断)``；
  含 ``［自动降级］`` 且含 ``当前未持有该标的`` → ``卖出(推断)``；含
  ``［自动降级］`` 且含 ``原结论「买入」`` → ``买入(推断)``；不含任何规则
  标记的行原判就是最终 ``action``（``买入(推断)`` / ``持有(推断)`` /
  ``卖出(推断)``，表示「没被改写过」）。带规则标记但对不上上述文案 →
  ``unknown(推断)``；列里有值但认不出 → ``unknown``（不带后缀）。
* 逐行判定，所以同一张表可以同时出现列口径组和 ``(推断)`` 组；列值为
  NULL 的历史行不会因为新行有列值就变成 ``unknown``。
* 组顺序固定：``买入`` → ``买入(推断)`` → ``持有`` → ``持有(推断)`` →
  ``卖出`` → ``卖出(推断)`` → ``unknown`` → ``unknown(推断)``，空组不出现；
  每组 ``n`` 是信号行数，各组之和恒等于 ``rows``。
* 文本块放在 ``--by-source`` 之后，每行形如
  ``买入(推断)  观测 2 条（组内 3 行）  5 日 +1.02% 胜率 33.3%``；分数
  分布口径与 ``--by-source`` 相同（``candidate_score``，至少一组有有效分数
  时才出现）。``--action`` 先过滤最终动作，再按原判分组。
* JSON 的 ``raw_actions`` 键追加在 ``sources`` 之后、``action`` 之前，结构
  与 ``sources`` 对齐（``buckets`` / ``inferred`` / ``note``）；``inferred``
  表示至少有一行是推断出来的。

按大盘档位分组（``--by-regime``，默认关闭）：

* 档位取**信号日**当天的大盘判定：信号日 = 该行 ``created_at`` 的前 10 个
  字符（``YYYY-MM-DD``，不解析不校验）；行里没有这一列时才退到归一后的
  ``day``。判定惰性调用 ``market_regime.regime_as_of(day)``（只读库存、
  不联网），**每个信号日只算一次**（dict 缓存）。
* 任何异常、返回非 dict、``regime`` 取不到、或值不是 ``进攻`` / ``中性`` /
  ``防御`` 之一（比如数据不足时的「未知」）一律记 ``unknown``，绝不向上抛
  —— 档位是附加维度，取不到不该让整份报告失败。
* 组顺序固定 ``进攻`` → ``中性`` → ``防御`` → ``unknown``，空组不出现；每组
  ``n`` 是信号行数（不看 K 线），各组之和恒等于 ``rows``。
* 文本块放在 ``--by-raw-action`` 之后，每行形如
  ``防御  观测 17 条（组内 30 行）  5 日 +2.90% 胜率 88.2%``；某个 horizon
  没有有效观测时均值 / 胜率写 ``n/a``。分数分布与 ``--by-source`` 同口径
  （``candidate_score``，至少一组有有效分数时才出现）。
* JSON 的 ``regimes`` 键追加在 ``raw_actions`` 之后、``action`` 之前，结构
  与 ``sources`` 对齐（``buckets`` / ``note``；buckets 每项
  ``regime`` / ``n`` / ``horizons``）。

按风控结果分组（``--by-risk``，默认关闭）：

* 分组键读 ``signals.passed_risk``：``1`` / ``True`` 记「通过」，``0`` /
  ``False`` 记「被拦」，``NULL`` / 缺列 / 其它取值记 ``unknown``。
  ``reject_reason`` 列一起读出（缺列时行里没有这个键），但本报告只按
  通过 / 被拦分组，不展开拒绝原因。
* 组顺序固定 ``通过`` → ``被拦`` → ``unknown``，空组不出现；每组 ``n`` 是
  信号行数（不看 K 线），各组之和恒等于 ``rows``。老库没有 ``passed_risk``
  列时整块省略，不拿 ``reject_reason`` 或动作去猜。
* 文本块放在 ``--by-regime`` 之后：第一行形如
  ``风控行数：通过=9  被拦=36  unknown=0（合计 490）``（三组都列，含 0）；
  每组一行各周期均值 / 胜率，再一行动作分布（只列非零项，全零写「无」）；
  某个周期没有有效观测时写 ``{h} 日 无观测``。
* JSON 的 ``risks`` 键**追加在最后**（``regimes`` 之后）；与 ``--action``
  同用时 ``action`` 排在 ``risks`` 之前，保证 ``risks`` 仍是最后一个键。
  buckets 每项 ``risk`` / ``n`` / ``horizons`` / ``actions``。

按资产类型分组（``--by-type``，默认关闭）：

* 分组键读 ``signals.candidate_type``（候选的 ``instrument_type``）：
  ``etf_sector`` / ``etf_broad`` / ``etf_strategy`` / ``stock``；大小写与
  首尾空白先归一（``ETF_SECTOR`` / ``" stock "`` 都命中），空串 / NULL /
  非字符串 / 其它取值一律 ``unknown``。
* 组顺序固定 ``etf_sector`` → ``etf_broad`` → ``etf_strategy`` → ``stock``
  → ``unknown``，空组不出现；每组 ``n`` 是信号行数（不看 K 线），各组之和
  恒等于 ``rows``。老库没有 ``candidate_type`` 列或整列为 NULL 时全部归
  ``unknown``，不报错（块照常出现；这点和 ``--by-risk`` 缺列即整块省略不同）。
* 文本块放在 ``--by-risk`` 之后：说明行形如
  ``类型行数：etf_sector=3  etf_broad=0  …（合计 12）``（五组都列，含 0）；
  每组一行各周期均值 / 胜率；某个周期没有有效观测时写 ``{h} 日 无观测``。
* JSON 的 ``types`` 键**追加在最后**（``risks`` 之后）；与 ``--action`` 同用
  时 ``action`` / ``risks`` 排在 ``types`` 之前，保证 ``types`` 仍是最后一个
  键。buckets 每项 ``type`` / ``n`` / ``horizons``。

按档位注入分组（``--by-context``，默认关闭）：

* 分组键读 ``signals.market_context`` —— 这一次分析有没有把大盘档位交给模型：
  ``1`` / ``True`` / ``1.0`` / ``"1"`` 记「给了」，``0`` / ``False`` /
  ``0.0`` / ``"0"`` 记「没给」；``NULL`` / 缺列 / 其它任何取值（``"yes"`` /
  ``2`` / 空串 …）记「未知」。``bool`` 是 ``int`` 的子类，先判 ``bool`` 再判
  数值，免得 ``True`` 走整数分支。
* 组顺序固定「给了」→「没给」→「未知」，空组不出现；每组 ``n`` 是信号行数
  （不看 K 线），各组之和恒等于 ``rows``。每行都打 ``context`` 标记（与
  ``--by-type`` 一样），所以老库没有 ``market_context`` 列时全部落「未知」，
  ``contexts`` 块照常出现、不报错 —— 这是设计选择，与 ``types`` 缺列时的行为
  一致（``--by-risk`` 是缺列即整块省略，两者口径不同）。
* 文本块放在 ``--by-type`` 之后：第一行形如
  ``上下文行数：给了=3  没给=1  未知=2（合计 6）``（三组都列，含 0）；每组
  一行各周期均值 / 胜率，某个周期没有有效观测时写 ``{h} 日 无观测``。行格式
  与 ``_type_block`` 完全一致 —— 这一维只出「行数 + 各 horizon 均值 / 胜率」，
  不算分数分布（分数分布已由 ``--by-source`` / ``--by-raw-action`` /
  ``--by-regime`` 承担）。
* 「两臂构成」诊断：**只在「给了」「没给」两臂都有行时**出现（只有一臂、或
  全部落「未知」时整段省略 —— 没有第二臂就没有「失衡」可看）。在组行之后
  追加两行，形如
  ``给了  218 行｜可买 52.7%｜类型 etf_sector 48% stock 41%｜分数 0.649``，
  用来核对 A/B 两组是不是同一批货色：构成差太远时，两臂的收益差不能当
  「档位注入」的因果。可买比例 = 组内**有价格**的行里一手（100 股）买得起
  的占比，单标预算 1120 元（5600 × 0.2，与 ``capital_scan`` 同口径），价格
  取 ``signals.candidate_price``；一行价格都没有时写 ``可买 n/a``。类型按
  ``etf_sector`` → ``etf_broad`` → ``etf_strategy`` → ``stock`` →
  ``unknown`` 固定顺序、0 个的类型不印；分数均值取 ``candidate_score``
  的真实数值（全缺写 ``n/a``），保留 3 位小数。整行超过 100 显示列时按
  ``｜`` 折行，续行缩进 2 列。
* JSON 的 ``contexts`` 键**追加在 ``types`` 之后**（整个 payload 的最后一个
  键）；与 ``--action`` 同用时 ``action`` / ``risks`` / ``types`` 都排在
  ``contexts`` 之前。buckets 每项 ``context`` / ``n`` / ``horizons``；两臂
  都有行时「给了」「没给」两项再各多一个 ``composition`` 键（``rows`` /
  ``buyable_ratio`` / ``types`` / ``score_mean``）。「未知」不算臂，不带这个
  键。

按月切分横截面 IC（``--by-month``，默认关闭）：

* ``monthly_ic(items)`` 先按 ``day[:7]``（``YYYY-MM``）分组，再对每个月单独
  调用 ``cross_section_ic``；所以每月内部仍是「单日 >= 5 条」的同日截面。
* 某月有信号但没有任何有效截面时，该月条目**保留**：``sections=0``、各指标
  ``mean=None``；不静默丢月份，否则「没数据」和「被跳过」分不清。
* ``day`` 缺失 / 非字符串 / 前 7 位不是合法 ``YYYY-MM`` 的条目统一归
  ``unknown`` 月，排在所有真实月份之后。
* 文本段追加在每个 horizon 的「同日横截面 rank IC」表之后，形如
  ``2026-06  截面 5  分数 -0.312（有效 4 天） ...``，每行不超过 100 显示列。
* ``--json`` 在 payload **最末尾**追加 ``months``：每个 horizon 一个
  ``{"horizon", "months", "note"}`` 块，块内 ``months`` 按月份升序。默认关闭
  时不追加该键，输出与旧版逐字节一致。

按动作过滤（``--action 买入|卖出|持有``，默认不过滤）：

* 过滤发生在 ``analyse()`` **之前**：``load_signals`` 载入的行先过一遍
  ``filter_by_action``，之后的主表、置信度分位、同日 IC、``--stability`` 与
  ``--by-source`` 分组就自动只算这一个动作。
* 这解决的口径问题：``rule_upgrade`` 只可能出现在「买入」（候选被
  ``enforce_ceiling`` 从持有升上来），而 ``model`` 组里绝大多数是「持有」；
  不过滤时直接比两组的均值，等于拿「持有 vs 买入」当「来源差异」，同义反复。
* 文本输出只在标题行后补一句 ``动作：仅买入``；``--json`` 只在过滤时把
  ``action`` 键追加到 payload **末尾**（排在 ``kinds`` / ``stability`` /
  ``sources`` 之后），不传时输出与旧版逐字节一致。过滤后 0 行走既有的
  「没有可分析的信号」路径，不新增特判。

默认剔除「分析失败」占位行（``--include-failures`` 可还原）：

* 生产库 ``signals`` 里有一类失败占位行：``action=持有``、
  ``confidence=0.0``、``reasoning`` 以 ``分析异常`` 开头、
  ``reject_reason='分析失败，禁止作为交易建议'``。它们不是决策，却会被旧口径
  当成「持有 + 低置信度」记进每一张统计表（490 条 real 里 128 条这种行）。
* 判定只看 ``reasoning``（``is_failure_row``）：是字符串且 ``lstrip()`` 后以
  ``分析异常`` 开头才是失败行；**不看** ``confidence == 0`` —— 正常给分也可能
  正好是 0。``None`` / 非 Mapping / 缺列 / 空串 / 其它取值一律当正常行。
* 过滤点只有一个：``main()`` 取到行之后、``--action`` 与 ``analyse()`` 之前调
  一次 ``split_failures``，所以主表、同日 IC、置信度分位、``--stability`` 与
  全部 ``--by-*`` 分组自动同口径。``analyse()`` 本身不判失败行（单元测试直接
  喂行时口径不变）。
* 计数在 ``--action`` 之前取：``--action 买入`` 时报的仍是「库里剔掉了多少
  行」，不会被动作过滤抢先减掉。
* 只有真剔掉 >0 行时输出才变：文本在标题行（和 ``--action`` 提示行）之后、
  「基准」行之前多一句 ``已排除分析失败 128 行（--include-failures 可还原）``；
  ``--json`` 在 payload **最末尾**多一个整数键 ``failures``。干净库（0 行
  失败）上默认输出仍与旧版逐字节一致。``--include-failures`` 则不过滤、不打
  印、不落键，全部行照旧参与统计，输出与改动前逐字节一致。

基准口径（``--bench index|pool``，默认 ``index``）：

* ``index``（默认）= 个股收益 − 沪深300（``IDX000300``）自身序列同日的 n 日
  收益；这就是改动前唯一的算法，输出逐字节一致。
* ``pool`` = 个股收益 − **同日候选池等权收益**（``pool_returns``）：取当天
  ``screening_results`` 文档里的 ``candidates``（``code`` / ``stock_code``），
  每只按同一套收益定义（``day`` 收盘 → 其后第 n 个交易日收盘）算收益，再取
  等权均值；某只候选取不到收益就不进这一天这个周期的均值，可用候选
  < ``MIN_POOL_SIZE``（5）只的 ``(day, horizon)`` 整天不计。出场日按交易日
  日历（``IDX000300`` 的日期序列）定位，与 ``recommendation_review`` 的池内
  口径一致；均值同样是百分数（pp），与 ``ret`` 同单位。
* 配平：某条信号所在 ``(day, horizon)`` 没有池子均值时，该条在**该周期**不计
  入超额统计；``pool_unmatched``（文本「配平」行）按**信号**计 —— 一条信号
  只要有一个周期配不上就算未配平，它在配得上的周期里仍照常计入。分母是
  payload 的 ``rows``，所以文本能直接读成「能配平 x / 总信号 y」。
* 未配平再按原因拆两段（``pool_out_of_range`` / ``pool_no_pool``，两者之和
  恒等于 ``pool_unmatched``）：全部周期的出场日都越过交易日历末日（信号日在
  日历末尾、其后不足 n 个交易日，或信号日整个晚于日历末日）记「未到期」；
  至少一个周期窗口在范围内、只是当天没有池子（文档缺失 / 可用候选 <5 只）
  记「池子缺失」。日历取不到时判断不了窗口，全部记「池子缺失」。
* 池子取数失败（Mongo 不可用、文档读不到、指数没有 K 线、单只 K 线缺失）一律
  降级：缺的候选不进均值、缺的 ``(day, horizon)`` 不出现、全空就超额列留空
  —— 只读分析器不能因为基准取不到就崩，``pool_returns`` 也不抛异常。
* 文本模式只在 pool 模式下补三行：``基准：同日候选池（等权，池子不足 5 只的
  日子不计）``、``池内基准取数：daily_bars_frozen（截至 YYYY-MM-DD）`` 与
  ``配平：x/y（未到期 a｜池子缺失 b）``（两段各自只在 >0 时出现，都 0 时退回
  ``配平：x/y``），插在 ``--action`` / ``--failures`` 提示之后、原有的
  ``基准 IDX000300：…`` 行之前；超额表头改成
  ``超额（相对 同日候选池，pp）``，池子不可用时写「池子不可用，已跳过」。
* 分组块（``--by-source`` / ``--by-raw-action`` / ``--by-regime`` /
  ``--by-risk`` / ``--by-type`` / ``--by-context``）的分组行印的仍是**裸收益**
  ``ret``（不随 ``--bench`` 变，那正是 ``summary`` 的口径）；pool 模式下每个
  周期后缩进两格补一行 ``池内超额 +x.xx%（中位 +y.yy，胜率 z.z%，n=N）``，值
  是该组该周期**组内全部动作**的 ``excess`` 汇总（与超额表同口径）。
  ``--by-risk`` / ``--by-type`` / ``--by-context`` 把多个周期拼成一行，补充
  行自带 ``N 日`` 前缀；``--by-source`` / ``--by-raw-action`` / ``--by-regime``
  逐周期一行，补充行紧跟对应分组行。组内一条超额观测都没有（池子缺失或不足
  5 只）时写 ``池内超额 n/a``。``--by-kind`` 的桶表本来就有超额列，不重复
  印；``index``（默认）模式一行都不加，六个块的文本与旧版逐字节一致。
* ``--bench-bars frozen|live``（默认 ``frozen``）只换 pool 的池内基准取数集合：
  ``frozen`` = ``daily_bars_frozen``（42.2 的冻结快照，可复现；仍受
  ``QUANT_BARS_COLLECTION`` 影响），``live`` = 线上 ``daily_bars``（数据补得
  更近，会随时间漂移）。日历（``IDX000300``）与候选 K 线都取这个集合，个股
  收益仍按原取数器；``--bench index`` 时忽略且不告警。
* ``--json`` 只在 pool 模式把 ``pool_unmatched`` / ``pool_out_of_range`` /
  ``pool_no_pool`` / ``bench_bars``（``"frozen"`` / ``"live"``）与 ``bench``
  （值 ``"pool"``）追加到 payload **最末尾**，``bench`` 是最后一个键；同时上述
  六个分组 section 各多一个 ``pool_excess``（``{"n","mean","median","win_rate"}``，
  组内没有超额观测时是 ``null``）。``index`` 模式不追加任何键（含
  ``pool_excess``），输出与旧版逐字节一致。``--bench`` 的取值只有 ``index`` /
  ``pool``、``--bench-bars`` 只有 ``frozen`` / ``live``，给错由 argparse 返回 2。

只依赖标准库。CLI 非法参数返回 2，空数据 / 无基准 / 取数失败给出可读提示并
返回 0；``--json`` 的键序固定，便于跨机器 diff。``--by-kind`` /
``--stability`` / ``--by-source`` / ``--by-raw-action`` / ``--by-regime`` /
``--by-risk`` / ``--by-type`` / ``--by-context`` / ``--by-month`` 关闭时
（默认）不追加任何分组键（唯一常驻变化是 IC 的「分数」行 / ``score`` 键）；
打开时新增键 ``kinds`` / ``stability`` / ``sources`` / ``raw_actions`` /
``regimes`` / ``risks`` / ``types`` / ``contexts`` / ``months`` **追加在既有键
之后**（顺序固定为 ``kinds`` → ``stability`` → ``sources`` → ``raw_actions``
→ ``regimes`` → ``risks`` → ``types`` → ``contexts``；``--by-month`` 的
``months`` 永远最后），不改既有键序。``--action`` 同理只在过滤时把 ``action``
追加在最后；若同时打开 ``--by-risk`` / ``--by-type`` / ``--by-context``，
``action`` 插在 ``risks`` / ``types`` / ``contexts`` 之前，``contexts`` 保持
最后一个分组键；再开 ``--by-month`` 时 ``months`` 排在 ``failures`` 之后。整个
payload 的最后一个键默认是 ``months``（或 ``failures``）；``--bench pool`` 时
``pool_unmatched`` / ``pool_out_of_range`` / ``pool_no_pool`` / ``bench_bars`` /
``bench`` 追加在它们之后，``bench`` 永远最后。
"""
from __future__ import annotations

import argparse
import json
import math
import os
import sqlite3
import sys
from collections import defaultdict
from collections.abc import Iterable, Mapping
from datetime import date
from pathlib import Path
from statistics import fmean, median

# 直接 `python backend/scripts/analysis_value.py` 时把仓库根目录放回 sys.path；
# `python -m backend.scripts.analysis_value` 和测试导入时 __package__ 非空，不动。
if __package__ in (None, ""):
    _here = Path(__file__).resolve()
    if len(_here.parents) >= 3:
        sys.path.insert(0, str(_here.parents[2]))

from backend.engine import bar_store  # noqa: E402
from backend.engine.factor_ic import _spearman  # noqa: E402
from backend.engine.recommendation_track import (  # noqa: E402
    LINE_WIDTH,
    _clip,
    _display_width,
    _fetch_series,
    _iso_day,
    _num,
    _pad_cell,
    _price,
    _round,
    _series_pair,
    forward_return,
)

DEFAULT_BENCHMARK = "IDX000300"
DEFAULT_HORIZONS = (5, 10, 20)
DEFAULT_BARS_COLLECTION = "daily_bars_frozen"
ACTION_ORDER = ("买入", "持有", "卖出")
ACTION_ORDINAL = {"买入": 2, "持有": 1, "卖出": 0}
# --action 的 choices：只公开中文动作（英文别名只在归一函数里认，不进 CLI）。
ACTION_FILTER_CHOICES = ("买入", "卖出", "持有")
MIN_CROSS_SECTION = 5

# 基准口径（--bench）：index = 沪深300（默认，旧行为）；pool = 同日候选池等权。
BENCH_INDEX = "index"
BENCH_POOL = "pool"
BENCH_CHOICES = (BENCH_INDEX, BENCH_POOL)
# 池子可用样本少于此数的那一天不计：样本太少时一只票就能把均值拉走，宁可留空。
MIN_POOL_SIZE = 5
BENCH_INDEX_LINE = "基准：沪深300"
BENCH_POOL_LINE = "基准：同日候选池（等权，池子不足 %d 只的日子不计）" % MIN_POOL_SIZE
# --bench-bars：只换 ``--bench pool`` 的池内基准取数集合（建日历的指数与池子
# K 线都跟着换）；个股收益仍按 ``make_series_for`` 的默认/环境变量取数，所以
# ``--bench index`` 时整组参数忽略（不告警、不进 JSON）。
BENCH_BARS_FROZEN = "frozen"
BENCH_BARS_LIVE = "live"
BENCH_BARS_CHOICES = (BENCH_BARS_FROZEN, BENCH_BARS_LIVE)
LIVE_BARS_COLLECTION = "daily_bars"
# 池内基准行后面的取数注记：集合名 + 日历末日（末日未知时用无截止日的那条）。
POOL_BARS_LINE = "池内基准取数：{}（截至 {}）"
POOL_BARS_LINE_NO_CUTOFF = "池内基准取数：{}"

# 分位边界：正好 0.50 / 0.60 / 0.70 归后一档（与 42.2 的 `q=` 链一致）。
BUCKETS = (
    ("<0.50", None, 0.50),
    ("0.50-0.60", 0.50, 0.60),
    ("0.60-0.70", 0.60, 0.70),
    (">=0.70", 0.70, None),
)

PAYLOAD_KEYS = (
    "mode",
    "benchmark",
    "benchmark_available",
    "since",
    "rows",
    "days",
    "first_day",
    "last_day",
    "horizons",
    "error",
)
# --action：只有过滤时才追加这个键，且永远排在最后（kinds/stability/sources
# 之后）；不传时 payload 的键序与旧版完全一致，默认输出逐字节不变。
PAYLOAD_ACTION_KEY = "action"
ACTION_FILTER_LINE = "动作：仅{}"
# --bench pool：只在 pool 模式追加，且永远排在 payload 最末（pool_unmatched
# 在 bench 之前，bench 是最后一个键）；index 模式不出现，默认输出逐字节不变。
PAYLOAD_BENCH_KEY = "bench"
PAYLOAD_POOL_UNMATCHED_KEY = "pool_unmatched"
# 未配平的两段原因：out_of_range = 信号日 + horizon 越过日历末日（还没到期）；
# no_pool = 信号日在范围内，但当天没有池子均值（文档缺失 / 可用候选 <5 只）。
# 两者之和恒等于 pool_unmatched。
PAYLOAD_POOL_OUT_OF_RANGE_KEY = "pool_out_of_range"
PAYLOAD_POOL_NO_POOL_KEY = "pool_no_pool"
# --bench-bars：只在 pool 模式追加，排在 bench 之前（bench 仍是最后一个键）。
PAYLOAD_BENCH_BARS_KEY = "bench_bars"
POOL_MATCH_LINE = "配平：{}/{}"
POOL_MATCH_SEGMENT_SEP = "｜"
POOL_OUT_OF_RANGE_LABEL = "未到期 {}"
POOL_NO_POOL_LABEL = "池子缺失 {}"
# 分析失败占位行（reasoning 以「分析异常」开头；生产库 490 条 real 里 128 条）：
# 不是决策，默认整行剔除。判据只认 reasoning —— confidence==0 也可能是正常给分。
# 只有真剔掉 >0 行时才多一行提示 / 一个 `failures` 键（干净库上默认输出仍与
# 旧版逐字节一致）；--include-failures 完全回到旧口径。
FAILURE_PREFIX = "分析异常"
PAYLOAD_FAILURES_KEY = "failures"
FAILURE_FILTER_LINE = "已排除分析失败 {} 行（--include-failures 可还原）"
SECTION_KEYS = ("horizon", "observations", "tiers", "excess", "ic", "buckets")
TIER_KEYS = ("action", "ordinal", "n", "mean", "median", "win_rate")
EXCESS_KEYS = ("available", "rows")
# --bench pool 的分组块池内超额：只在 pool 模式给每个分组 section（sources /
# raw_actions / regimes / risks / types / contexts 的 horizons[*]）追加
# `pool_excess` —— 该组该周期**组内全部动作**的超额汇总（与 `summary` 同口径，
# 只是值取 excess）。`summary` 仍是裸收益，所以文本分组行也仍印裸收益，池内
# 超额另起一行。index 模式既不出键也不出行，默认输出逐字节不变；组内一条超额
# 观测都没有（池子缺失/不足 5 只）时值为 None，文本印「池内超额 n/a」。
POOL_EXCESS_KEY = "pool_excess"
POOL_EXCESS_KEYS = ("n", "mean", "median", "win_rate")
POOL_EXCESS_LABEL = "池内超额"
# 两个空格缩进 + 标签（拼行块自带周期时是「池内超额 5 日」）。
POOL_EXCESS_FULL_LINE = "  {} {}（中位 {}，胜率 {}，n={}）"
POOL_EXCESS_EMPTY_LINE = "  {} n/a"
# --dual-bench（只配合 --bench pool）：每个分组 section 在池内超额行**之前**
# 再印一行指数超额 —— 同一组同一周期的信号相对沪深300 的超额，与池内超额
# 同口径（同一个 summarise），只是基准换成指数。池内超额已经扣掉同日候选池
# 均值，指数超额没扣，两行之差就是这组的候选池 beta；组间差异里有多少只是
# 池子涨跌，一眼可见。键只在 dual 且有数据时落，默认 / --bench index 下
# 文本与 JSON 都与旧版逐字节一致。
DUAL_BENCH_LABEL = "指数超额"
INDEX_EXCESS_KEY = "index_excess"
INDEX_EXCESS_KEYS = POOL_EXCESS_KEYS
INDEX_EXCESS_FULL_LINE = "  {} {}（中位 {}，胜率 {}，n={}）"
INDEX_EXCESS_EMPTY_LINE = "  {} n/a"
IC_KEYS = ("min_obs", "sections", "days", "confidence", "action")
# 同日 IC 的第三个排序变量：分数（signals.candidate_score）。`score` 只作为
# 附加键追加在 `action` 之后；三个变量全都没有有定义的 IC 时保持旧结构
# （`IC_KEYS` 不变），所以无截面数据的老报告仍然逐字节一致。
IC_SCORE_KEY = "score"
IC_FULL_KEYS = IC_KEYS + (IC_SCORE_KEY,)
METRIC_KEYS = ("n", "mean", "median", "positive")
BUCKET_KEYS = ("bucket", "low", "high", "n", "mean", "median", "win_rate")

# --by-month：把同日 IC 再按自然月切开，看均值符号逐月是否稳定。月份键直接
# 取 `day[:7]`；脏 day 统一归 unknown 月并排在最后。`months` 只在开关打开时
# 追加，且永远是 payload 的最后一个键，默认输出逐字节不变。
MONTHLY_PAYLOAD_KEY = "months"
MONTHLY_UNKNOWN = "unknown"
# 顺序与文本示例一致：分数、置信度、动作（不是 _ic_table 的置信度/动作/分数）。
MONTHLY_METRIC_KEYS = (IC_SCORE_KEY, "confidence", "action")
MONTHLY_METRIC_LABELS = {
    IC_SCORE_KEY: "分数",
    "confidence": "置信度",
    "action": "动作",
}
MONTHLY_TITLE = "按月横截面 rank IC（单日 >=5 条）"
MONTHLY_EMPTY_TEXT = "（没有可用观测，无法按月切分）"
MONTHLY_NOTE = (
    "按 day[:7] 分月，每月独立调用 cross_section_ic（单日仍要求 >=5 条）；"
    "sections 是该月有效截面天数。无有效截面的月份保留，各指标 mean=None；"
    "day 缺失/非字符串/月份格式非法的条目归 unknown 月并排在最后。"
)
MONTHLY_KEYS = ("months", "note")
MONTHLY_MONTH_KEYS = ("month", "sections", "metrics")
MONTHLY_HORIZON_KEYS = ("horizon",) + MONTHLY_KEYS

# --by-kind：桶顺序固定；每个观测只进一个桶，n 之和恒等于 rows。
KIND_ORDER = ("deep", "fast", "unknown")
KIND_UNKNOWN = "unknown"
KIND_NOTE = (
    "注意：深析名额只给当天评分最高的 1 只，deep/fast 混着"
    "「高分 vs 低分」的选择偏差，不能直接比较。"
)
KINDS_KEYS = ("buckets", "note")
KIND_KEYS = ("kind", "n", "horizons")
KIND_SECTION_KEYS = ("horizon", "observations", "tiers", "excess")

# --stability：flips 只看线性相邻对，不首尾相接；runs = flips + 1。
STABILITY_KEYS = ("overall", "by_kind")
STABILITY_STAT_KEYS = ("signals", "sequences", "flips", "runs", "mean_run")
STABILITY_KIND_KEYS = ("kind",) + STABILITY_STAT_KEYS

# --by-source：来源组名。列口径只认 model / rule_upgrade / rule_floor；每行
# 逐行判断：缺列 / NULL / 空串或纯空白时回退到 reasoning 推断，且只敢认「自动
# 升级」——降级文案（［自动降级］/评分不足…）来源不止一种，不猜 rule_floor；
# 非空但认不出的列值记 unknown，不回退推断。空组的顺序也固定，便于跨机器
# diff；推断组名带 (推断) 后缀，绝不会和列口径的组混在一起（同一张表可并存）。
SOURCE_MODEL = "model"
SOURCE_RULE_UPGRADE = "rule_upgrade"
SOURCE_RULE_FLOOR = "rule_floor"
SOURCE_UNKNOWN = "unknown"
SOURCE_INFERRED_SUFFIX = "(推断)"
SOURCE_UPGRADE_MARK = "［自动升级］"
SOURCE_COLUMN_VALUES = (SOURCE_MODEL, SOURCE_RULE_UPGRADE, SOURCE_RULE_FLOOR)
SOURCE_INFERRED_UPGRADE = SOURCE_RULE_UPGRADE + SOURCE_INFERRED_SUFFIX
SOURCE_INFERRED_MODEL = SOURCE_MODEL + SOURCE_INFERRED_SUFFIX
SOURCE_ORDER = (
    SOURCE_MODEL,
    SOURCE_RULE_UPGRADE,
    SOURCE_RULE_FLOOR,
    SOURCE_INFERRED_UPGRADE,
    SOURCE_INFERRED_MODEL,
    SOURCE_UNKNOWN,
)
SOURCE_INFERRED_GROUPS = (SOURCE_INFERRED_UPGRADE, SOURCE_INFERRED_MODEL)
SOURCE_NOTE = (
    "缺列或该行 NULL/空串时按 reasoning 推断；只认［自动升级］，其余 "
    "model(推断)，认不出记 unknown。"
)
SOURCES_KEYS = ("buckets", "inferred", "note")
SOURCE_KEYS = ("source", "n", "horizons")
SOURCE_SECTION_KEYS = ("horizon", "observations", "summary", "tiers", "excess")
SOURCE_SUMMARY_KEYS = ("n", "mean", "median", "win_rate")

# --by-source 的分数分布：分数取 signals.candidate_score（真正的 int/float 才算，
# bool / None / NaN / inf / 字符串一律算缺）。新键与新文本行整体门控在「至少一个
# 来源组有有效分数」上——老库缺列或整列 NULL 时，文本与 JSON 必须逐字节不变，
# 所以不能无条件追加 score / small_sample / small_sample_min。
SMALL_SAMPLE_MIN = 20
SOURCE_SCORE_DIGITS = 4
SOURCE_SCORE_KEYS = ("mean", "median", "n", "missing")
SOURCE_FULL_KEYS = SOURCE_KEYS + ("score", "small_sample")
SOURCES_FULL_KEYS = SOURCES_KEYS + ("small_sample_min",)
SOURCE_SMALL_TEXT = f"样本不足（<{SMALL_SAMPLE_MIN}），不作结论"
SOURCE_SMALL_MARK = "｜" + SOURCE_SMALL_TEXT
SOURCE_SCORE_EMPTY = "分数 无可用值"

# --by-raw-action：按模型**原判**分组。列口径直接读 signals.raw_action（规则
# 改动作之前的值）；该列为 NULL / 空串时按 reasoning 反推（历史行没有新列，
# 刚补列时也全是 NULL）。推断规则只认 signal_history 里两类固定文案，认不出
# 就记 unknown，不猜。组顺序固定为 买入 → 持有 → 卖出 → unknown，同一动作
# 内列口径在前、推断组在后；组名带 (推断) 的永远不会和列口径混在一起。
RAW_ACTION_UNKNOWN = "unknown"
RAW_ACTION_BASE_ORDER = ACTION_ORDER + (RAW_ACTION_UNKNOWN,)
RAW_ACTION_INFERRED_SUFFIX = "(推断)"
RAW_ACTION_UPGRADE_MARK = "［自动升级］"
RAW_ACTION_DOWNGRADE_MARK = "［自动降级］"
RAW_ACTION_UPGRADE_ORIGINAL = "原结论「持有」"
RAW_ACTION_DOWNGRADE_UNHELD = "当前未持有该标的"
RAW_ACTION_DOWNGRADE_ORIGINAL = "原结论「买入」"
RAW_ACTION_ORDER = tuple(
    name
    for base in RAW_ACTION_BASE_ORDER
    for name in (base, base + RAW_ACTION_INFERRED_SUFFIX)
)
RAW_ACTION_NOTE = (
    "NULL 时按 reasoning 推断：升级→持有、降级未持有→卖出、"
    "降级原判买入→买入；带 (推断) 为反推。"
)
RAW_ACTIONS_KEYS = ("buckets", "inferred", "note")
RAW_ACTION_KEYS = ("raw_action", "n", "horizons")
RAW_ACTION_SECTION_KEYS = ("horizon", "observations", "summary")
RAW_ACTION_SUMMARY_KEYS = SOURCE_SUMMARY_KEYS
RAW_ACTION_FULL_KEYS = RAW_ACTION_KEYS + ("score", "small_sample")
RAW_ACTIONS_FULL_KEYS = RAW_ACTIONS_KEYS + ("small_sample_min",)
RAW_ACTION_SCORE_EMPTY = SOURCE_SCORE_EMPTY
RAW_ACTION_SMALL_TEXT = SOURCE_SMALL_TEXT
RAW_ACTION_SMALL_MARK = SOURCE_SMALL_MARK

# --by-regime：按**信号日**（created_at 前 10 位）当天的大盘档位分组。档位判定
# 惰性走 market_regime.regime_as_of()（只读库存、不联网），每个信号日只算一次；
# 异常 / 非 dict / 取不到 / 不是三档之一（数据不足时它返回「未知」）都记
# unknown，绝不抛出——档位是附加维度，取不到不该让整份报告失败。组顺序固定为
# 进攻 → 中性 → 防御 → unknown，各组之和恒等于 rows。
REGIME_ATTACK = "进攻"
REGIME_NEUTRAL = "中性"
REGIME_DEFENSE = "防御"
REGIME_UNKNOWN = "unknown"
REGIME_VALUES = (REGIME_ATTACK, REGIME_NEUTRAL, REGIME_DEFENSE)
REGIME_ORDER = REGIME_VALUES + (REGIME_UNKNOWN,)
REGIME_TITLE = "按大盘档位分组（regime；取不到的归 unknown）"
REGIME_COUNTS_PREFIX = "档位行数："
REGIME_NOTE = (
    "信号日（created_at 前 10 位）当天的大盘档位；非进攻/中性/防御"
    "或缺数据一律记 unknown。"
)
REGIMES_KEYS = ("buckets", "note")
REGIME_KEYS = ("regime", "n", "horizons")
REGIME_SECTION_KEYS = RAW_ACTION_SECTION_KEYS
REGIME_SUMMARY_KEYS = SOURCE_SUMMARY_KEYS
REGIME_FULL_KEYS = REGIME_KEYS + ("score", "small_sample")
REGIMES_FULL_KEYS = REGIMES_KEYS + ("small_sample_min",)
REGIME_SCORE_EMPTY = SOURCE_SCORE_EMPTY
REGIME_SMALL_TEXT = SOURCE_SMALL_TEXT
REGIME_SMALL_MARK = SOURCE_SMALL_MARK

# --by-risk：按 signals.passed_risk 分「风控通过 / 被风控拦 / unknown」三组。
# 这一列是 SQLite INTEGER：1/True=通过、0/False=被拦；NULL、缺列或其它取值
# 一律 unknown。reject_reason 一起读出备用，不参与分组。组顺序固定为
# 通过 → 被拦 → unknown，各组之和恒等于 rows；老库没有 passed_risk 列时
# 整块省略，不猜。
RISK_PASS = "通过"
RISK_BLOCKED = "被拦"
RISK_UNKNOWN = "unknown"
RISK_ORDER = (RISK_PASS, RISK_BLOCKED, RISK_UNKNOWN)
RISK_TITLE = "按风控结果分组（passed_risk；NULL/缺列归 unknown）"
RISK_COUNTS_PREFIX = "风控行数："
RISK_ACTION_PREFIX = "动作 "
RISK_NOTE = (
    "passed_risk=1/True 记通过，0/False 记被拦；"
    "NULL、缺列或其它取值记 unknown。"
)
RISKS_KEYS = ("buckets", "note")
RISK_KEYS = ("risk", "n", "horizons", "actions")
RISK_SECTION_KEYS = RAW_ACTION_SECTION_KEYS
RISK_SUMMARY_KEYS = SOURCE_SUMMARY_KEYS

# --by-type：按 signals.candidate_type（即候选的 instrument_type）分组。取值
# 固定四类 etf_sector / etf_broad / etf_strategy / stock；缺列、NULL、空串或
# 非字符串一律 unknown。组顺序固定（不随字典序 / 读入顺序变化），空组不出现，
# 各组行数之和恒等于 rows。这一块只出「行数 + 各 horizon 均值 / 胜率」，不算
# 分数分布 —— 分数已经由 --by-source / --by-raw-action / --by-regime 承担。
TYPE_ETF_SECTOR = "etf_sector"
TYPE_ETF_BROAD = "etf_broad"
TYPE_ETF_STRATEGY = "etf_strategy"
TYPE_STOCK = "stock"
TYPE_UNKNOWN = "unknown"
TYPE_VALUES = (TYPE_ETF_SECTOR, TYPE_ETF_BROAD, TYPE_ETF_STRATEGY, TYPE_STOCK)
TYPE_ORDER = TYPE_VALUES + (TYPE_UNKNOWN,)
TYPE_TITLE = "按资产类型分组（candidate_type；缺列/NULL 归 unknown）"
TYPE_COUNTS_PREFIX = "类型行数："
TYPE_NOTE = (
    "candidate_type 即候选的 instrument_type；缺列、NULL、空串或"
    "非字符串一律记 unknown。"
)
TYPES_KEYS = ("buckets", "note")
TYPE_KEYS = ("type", "n", "horizons")
TYPE_SECTION_KEYS = RAW_ACTION_SECTION_KEYS

# --by-context：按 signals.market_context（这次分析有没有把大盘档位交给模型）
# 分「给了 / 没给 / 未知」三组。这一列是 SQLite INTEGER 三态：1 / True=给了，
# 0 / False=没给；NULL、缺列或其它任何取值一律「未知」。组顺序固定（给了 →
# 没给 → 未知），空组不出现，各组行数之和恒等于 rows。整块与 --by-type 同构：
# 缺列不是错误，contexts 照常出现、全部落「未知」（设计选择，与 types 一致；
# 这点和 --by-risk 缺列即整块省略不同）。收益行只出「行数 + 各 horizon 均值 /
# 胜率」，不算分数分布 —— type_report 不带分数，这里保持同构。额外的一段
# 「两臂构成」只在给了 / 没给两臂**都有行**时出现（见 COMPOSITION_*）。
CONTEXT_GIVEN = "给了"
CONTEXT_NOT_GIVEN = "没给"
CONTEXT_UNKNOWN = "未知"
CONTEXT_ORDER = (CONTEXT_GIVEN, CONTEXT_NOT_GIVEN, CONTEXT_UNKNOWN)
CONTEXT_TITLE = "按档位注入分组（market_context；缺列/NULL 归未知）"
CONTEXT_COUNTS_PREFIX = "上下文行数："
CONTEXT_NOTE = (
    "market_context=1/True 记「给了」，0/False 记「没给」；"
    "NULL、缺列或其它取值记「未知」。"
)
CONTEXTS_KEYS = ("buckets", "note")
CONTEXT_KEYS = ("context", "n", "horizons")
CONTEXT_SECTION_KEYS = RAW_ACTION_SECTION_KEYS

# 「两臂构成」诊断（给 --by-context 看的 A/B 失衡检查）。两臂 = 给了 / 没给；
# 只有两臂**都**有行时才落键与打印 —— 只有一臂时「两臂是否失衡」根本无从谈
# 起，硬印一行反而误导。口径与 capital_scan 的默认参数对齐：本金 5600 元 ×
# 单标上限 20% = 单标可动用 1120 元，一手 = 100 股，所以单价 ≤ 11.2 元算
# 「一手可买」。判定走整数分（112000 分），避免 11.2 * 100 的浮点边界翻脸。
CONTEXT_COMPOSITION_TITLE = "两臂构成（用于检查分组是否失衡）"
CONTEXT_COMPOSITION_ARMS = (CONTEXT_GIVEN, CONTEXT_NOT_GIVEN)
COMPOSITION_CAPITAL = 5600.0
COMPOSITION_POSITION_PCT = 0.2
COMPOSITION_LOT_SIZE = 100
COMPOSITION_BUDGET_CENTS = int(
    round(COMPOSITION_CAPITAL * COMPOSITION_POSITION_PCT * 100)
)
COMPOSITION_BUDGET = COMPOSITION_BUDGET_CENTS / 100.0
COMPOSITION_RATIO_DIGITS = 1
COMPOSITION_SCORE_DIGITS = 3
COMPOSITION_KEYS = ("rows", "buyable_ratio", "types", "score_mean")
CONTEXT_FULL_KEYS = CONTEXT_KEYS + ("composition",)

_ACTION_ALIASES = {
    "buy": "买入",
    "hold": "持有",
    "sell": "卖出",
}


class SignalDataError(RuntimeError):
    """信号库读不了（文件不存在 / 没有 signals 表 / 只读打开失败）。"""


# ---------------------------------------------------------------------------
# 参数与字段归一
# ---------------------------------------------------------------------------

def parse_horizons(value) -> tuple[int, ...]:
    """把 ``"1,5,10"`` / ``(1, 5)`` 归一成去重升序的正整数元组。

    0、负数、小数、空串都算非法，抛 ``ValueError``（CLI 会把它变成 rc=2）。
    """
    if value is None:
        return DEFAULT_HORIZONS
    if isinstance(value, str):
        parts: list = value.split(",")
    else:
        try:
            parts = list(value)
        except TypeError:
            raise ValueError("horizons 必须是逗号分隔的正整数") from None
    numbers: set[int] = set()
    for part in parts:
        text = str(part).strip()
        if not text:
            raise ValueError("horizons 里有空项")
        try:
            number = int(text, 10)
        except ValueError:
            raise ValueError(f"非法 horizon：{text!r}（必须是正整数）") from None
        if number < 1:
            raise ValueError(f"非法 horizon：{number}（必须 >= 1）")
        numbers.add(number)
    if not numbers:
        raise ValueError("horizons 不能为空")
    return tuple(sorted(numbers))


def parse_day(value) -> str | None:
    """严格 ``YYYY-MM-DD``；``2026-1-5`` / ``2026/01/05`` 都不认。"""
    if not isinstance(value, str):
        return None
    text = value.strip()
    if len(text) != 10:
        return None
    try:
        parsed = date.fromisoformat(text)
    except ValueError:
        return None
    return parsed.isoformat() if parsed.isoformat() == text else None


def normalise_bench(value) -> str:
    """基准口径归一：``pool``（大小写 / 首尾空白宽容）之外一律 ``index``。"""
    if isinstance(value, str) and value.strip().casefold() == BENCH_POOL:
        return BENCH_POOL
    return BENCH_INDEX


def bench_label(bench) -> str:
    """文本「基准：…」行用的一句话口径名。"""
    return BENCH_POOL_LINE if normalise_bench(bench) == BENCH_POOL else BENCH_INDEX_LINE


def normalise_bench_bars(value) -> str:
    """池内基准取数集合归一：``live``（大小写 / 首尾空白宽容）之外一律 ``frozen``。"""
    if isinstance(value, str) and value.strip().casefold() == BENCH_BARS_LIVE:
        return BENCH_BARS_LIVE
    return BENCH_BARS_FROZEN


def bench_bars_collection(choice=None) -> str:
    """``--bench-bars`` 对应的 bar_store 集合名。

    ``frozen`` 仍尊重 ``QUANT_BARS_COLLECTION``（与 :func:`make_series_for` 同
    口径：两者都不给时读 ``daily_bars_frozen``）；``live`` 固定读线上
    ``daily_bars``，不受环境变量影响。
    """
    if normalise_bench_bars(choice) == BENCH_BARS_LIVE:
        return LIVE_BARS_COLLECTION
    target = (os.getenv("QUANT_BARS_COLLECTION") or DEFAULT_BARS_COLLECTION).strip()
    return target or DEFAULT_BARS_COLLECTION


def pool_bars_line(choice=None, last_day=None) -> str:
    """池内基准那一行后面的取数注记：``池内基准取数：<集合>（截至 <末日>）``。

    末日未知时（取数失败 / 调用方直接喂 dict）省略「（截至 …）」—— 印一个
    ``（截至 -）`` 只会让读者以为是解析出错。
    """
    collection = bench_bars_collection(choice)
    day = _iso_day(last_day)
    if not day:
        return POOL_BARS_LINE_NO_CUTOFF.format(collection)
    return POOL_BARS_LINE.format(collection, day)


def _count(value) -> int:
    """payload 里的计数：只认非 ``bool`` 的 ``int``，其余（缺键 / None）按 0。"""
    if isinstance(value, int) and not isinstance(value, bool):
        return value
    return 0


def pool_match_line(payload: Mapping) -> str:
    """``配平：a/b``；两段未配平原因只在对应计数 >0 时写进括号。

    括号里的顺序固定为「未到期｜池子缺失」，两段都 0（全部配平）时只留旧式
    ``配平：a/b``。分隔符用全角竖线，和文本里其它并列项一致。
    """
    total = _count(payload.get("rows"))
    unmatched = _count(payload.get(PAYLOAD_POOL_UNMATCHED_KEY))
    line = POOL_MATCH_LINE.format(total - unmatched, total)
    segments: list[str] = []
    out_of_range = _count(payload.get(PAYLOAD_POOL_OUT_OF_RANGE_KEY))
    if out_of_range > 0:
        segments.append(POOL_OUT_OF_RANGE_LABEL.format(out_of_range))
    no_pool = _count(payload.get(PAYLOAD_POOL_NO_POOL_KEY))
    if no_pool > 0:
        segments.append(POOL_NO_POOL_LABEL.format(no_pool))
    if segments:
        line += "（" + POOL_MATCH_SEGMENT_SEP.join(segments) + "）"
    return line


def canonical_action(value) -> str | None:
    """把动作收成 ``买入/持有/卖出``；英文别名也认，未知动作返回 ``None``。"""
    if value is None:
        return None
    text = str(value).strip()
    if text in ACTION_ORDINAL:
        return text
    return _ACTION_ALIASES.get(text.casefold())


def action_ordinal(value) -> int | None:
    """动作序数：买入=2 / 持有=1 / 卖出=0；未知动作 ``None``。"""
    canonical = canonical_action(value)
    if canonical is None:
        return None
    return ACTION_ORDINAL[canonical]


def bucket_index(confidence) -> int:
    """置信度落在第几档；``None`` 当 0（与 ``confidence or 0`` 同口径）。"""
    number = _num(confidence)
    if number is None:
        number = 0.0
    if number < 0.50:
        return 0
    if number < 0.60:
        return 1
    if number < 0.70:
        return 2
    return 3


def normalise_kind(value) -> str:
    """把 ``analysis_kind`` 收成 ``deep`` / ``fast`` / ``unknown``。

    规则（与模块 docstring 一致，测试按这个验收）：

    * 只有字符串才可能命中；``None``、数字、布尔、bytes 一律 ``unknown``；
    * 先 ``strip`` 再 ``casefold``：``"Deep"`` / ``"DEEP"`` / ``" deep "``
      都归一成 ``deep``，``fast`` 同理；
    * 空串 / 空白串 / 其它取值（含字面量 ``"unknown"``）都归 ``unknown``；
    * signals 表没有这一列时，调用方拿不到值，也走 ``unknown``。
    """
    if not isinstance(value, str):
        return KIND_UNKNOWN
    text = value.strip().casefold()
    if text in ("deep", "fast"):
        return text
    return KIND_UNKNOWN


def normalise_type(value) -> str:
    """把 ``signals.candidate_type`` 收成固定组名。

    规则与 ``normalise_kind`` 一致（测试按这个验收）：

    * 只有字符串才可能命中；``None``、数字、布尔、bytes 一律 ``unknown``；
    * 先 ``strip`` 再 ``casefold``：``"ETF_SECTOR"`` / ``" etf_sector "`` 都
      归一成 ``etf_sector``，其余三类同理；
    * 空串 / 空白串 / 其它取值（含字面量 ``"unknown"``）都归 ``unknown``；
    * signals 表没有 ``candidate_type`` 列时调用方拿不到值，也走 ``unknown``。
    """
    if not isinstance(value, str):
        return TYPE_UNKNOWN
    text = value.strip().casefold()
    if text in TYPE_VALUES:
        return text
    return TYPE_UNKNOWN


def normalise_context(value) -> str:
    """把 ``signals.market_context`` 收成 ``给了`` / ``没给`` / ``未知``。

    这一列是 SQLite INTEGER 三态：``1`` = 这次分析把大盘档位交给了模型，
    ``0`` = 明确没给，``NULL`` = 未知（分析失败或历史行）。规则（测试按这个
    验收）：

    * ``bool`` 是 ``int`` 的子类，**先判 bool**：``True`` → 给了、``False``
      → 没给，不会因为 ``True == 1`` 走进整数分支；
    * ``int`` / ``float`` 只认值 1 / 0（``1.0`` / ``0.0`` 命中；``2`` /
      ``-1`` / ``0.5`` / NaN / inf 都不命中）；
    * 字符串只认去掉首尾空白后恰好是 ``"1"`` / ``"0"`` 的文本（``"1.0"`` /
      ``"yes"`` / 空串都不命中）—— 列是 INTEGER，出现别的字符串说明数据脏了，
      不去猜；
    * ``None`` / 缺列 / ``bytes`` / 容器等其它一切取值 → ``未知``。
    """
    if isinstance(value, bool):
        return CONTEXT_GIVEN if value else CONTEXT_NOT_GIVEN
    if isinstance(value, int):
        if value == 1:
            return CONTEXT_GIVEN
        if value == 0:
            return CONTEXT_NOT_GIVEN
        return CONTEXT_UNKNOWN
    if isinstance(value, float):
        if value == 1.0:
            return CONTEXT_GIVEN
        if value == 0.0:
            return CONTEXT_NOT_GIVEN
        return CONTEXT_UNKNOWN
    if isinstance(value, str):
        text = value.strip()
        if text == "1":
            return CONTEXT_GIVEN
        if text == "0":
            return CONTEXT_NOT_GIVEN
    return CONTEXT_UNKNOWN


def normalise_risk(value) -> str:
    """把 ``signals.passed_risk`` 收成 ``通过`` / ``被拦`` / ``unknown``。

    SQLite 里这一列是 INTEGER：``1`` / ``True`` 是通过，``0`` / ``False`` 是
    被拦；``NULL``、缺列、字符串 / 浮点 / 其它整数一律 ``unknown``。只认
    SQLite 会原样给出的 bool / int 两种类型，不把 ``"1"`` / ``1.0`` 这类脏值
    猜成通过 —— 风控状态是会拿来下结论的维度，宁可留白。
    """
    if isinstance(value, bool):
        return RISK_PASS if value else RISK_BLOCKED
    if isinstance(value, int) and value in (0, 1):
        return RISK_PASS if value else RISK_BLOCKED
    return RISK_UNKNOWN


def normalise_source_value(value) -> str | None:
    """把 ``decision_source`` 列的原始值收成 ``model`` / ``rule_upgrade`` /
    ``rule_floor``。

    只有字符串才可能命中（``strip`` + ``casefold``，``" Model "`` / ``"RULE_UPGRADE"``
    都归一成规范小写值）；``NULL`` / 空串 / 其它取值（含字面量 ``unknown``）
    一律返回 ``None``，由调用方决定记 ``unknown`` 还是回退推断。
    """
    if not isinstance(value, str):
        return None
    text = value.strip().casefold()
    if text in SOURCE_COLUMN_VALUES:
        return text
    return None


def source_value(row) -> str | None:
    """行里 ``decision_source`` 的归一值；**缺这个字段** / 值为 NULL /
    认不出 → ``None``。

    注意「缺字段」「字段为 NULL」和「写了但认不出」在这里都返回 ``None``：
    前两种算「这一行没写」，由 ``source_needs_inference`` 判成该推断；最后一
    种算「写了但看不懂」，记 ``unknown``，不回退推断。
    """
    if not isinstance(row, Mapping) or "decision_source" not in row:
        return None
    return normalise_source_value(row.get("decision_source"))


def source_needs_inference(row) -> bool:
    """这一行的结论来源是否只能靠 ``reasoning`` 推断（逐行判据）。

    与 ``raw_action_is_inferred`` 同一口径 —— 「列里没写」才推断：

    * 字段整个不存在（老库没补列）→ ``True``；
    * 值为 NULL → ``True``；
    * 值为空串 / 纯空白串 → ``True``；
    * 列里有非空值（哪怕是 ``加仓`` / ``manual`` / 字面量 ``unknown`` 这类
      认不出的值）→ ``False``：这是「写了但看不懂」，走列口径记 ``unknown``，
      绝不拿 ``reasoning`` 猜 —— 否则数据看着填满了，其实是猜的，更难发现；
    * 非 Mapping 的行 → ``True``（与 ``raw_action_is_inferred`` 一致；实际
      分组时这类行仍记 ``unknown``）。

    只用来决定「这一行要不要推断」；真实列值是否可识别仍由 ``source_value``
    判断。
    """
    if not isinstance(row, Mapping):
        return True
    if "decision_source" not in row:
        return True
    value = row.get("decision_source")
    if value is None:
        return True
    if isinstance(value, str) and not value.strip():
        return True
    return False


def source_is_inferred(rows) -> bool:
    """表里是否**存在任何一行**只能靠推断（逐行口径，混表时为 ``True``）。

    与 ``normalise_source`` 的自动判断共用 ``source_needs_inference``：每行
    独立判定，所以这个函数回答的是「有没有需要推断的行」，不再是「整张表是否
    只能靠推断」。

    * 空表 → ``False``（没有任何一行需要推断）；
    * 全是有可识别列值的行 → ``False``；
    * 只要混进一行缺列 / NULL / 空串（历史行、刚补列的行）→ ``True``；
    * 非空但认不出的列值**不算**需要推断（那是「写了但看不懂」，记
      ``unknown``），所以 ``[{"decision_source": "unknown"}]`` → ``False``。

    ``source_groups`` / ``analyse`` 早已改成逐行分组，列口径组和 ``(推断)``
    组可以同时出现；保留这个表级布尔值，是给「本报告有行是按 reasoning 推断
    的」这类提示语用。
    """
    items = list(rows)
    return any(source_needs_inference(row) for row in items)


def normalise_source(row, *, infer: bool | None = None) -> str:
    """把一行信号收成「结论来源」组名（固定取值见 ``SOURCE_ORDER``）。

    ``infer=None``（默认）**逐行**判断：``source_needs_inference`` 说这一行
    「没写」（缺字段 / NULL / 空串或纯空白）时回退到 ``reasoning`` 推断，不管
    字段在不在；列里有非空但认不出的值时，``infer`` 为假，走列口径记
    ``unknown``（不猜）。显式传 ``infer=True`` / ``infer=False`` 则强制走推断 /
    列口径（``infer=False`` 时读不到列值一律记 ``unknown``），给测试和特殊调
    用方留口子。

    推断口径只认 ``［自动升级］``（全角方括号）→ ``rule_upgrade(推断)``，
    其余一律 ``model(推断)``：``［自动降级］`` / ``评分不足`` 这类降级文案
    不猜 ``rule_floor``。非 Mapping 的行记 ``unknown``。

    逐行而不是整表：历史行永远不会有真实列值，整表口径会在字段开始写入的那
    天把既往行一次性钉成 ``unknown``；逐行口径下每一行各按各的来。
    """
    if not isinstance(row, Mapping):
        return SOURCE_UNKNOWN
    if infer is None:
        infer = source_needs_inference(row)
    if infer:
        reasoning = row.get("reasoning")
        text = reasoning if isinstance(reasoning, str) else ""
        if SOURCE_UPGRADE_MARK in text:
            return SOURCE_INFERRED_UPGRADE
        return SOURCE_INFERRED_MODEL
    return source_value(row) or SOURCE_UNKNOWN


def source_groups(rows) -> list[tuple[str, list]]:
    """按结论来源分组：``[(组名, 行), ...]``，固定顺序、空组不出现。

    逐行调 ``normalise_source(row)``（与 ``--by-raw-action`` 同一口径）：每行
    只会进一个组，所以各组行数之和恒等于输入行数；列口径组、``(推断)`` 组和
    ``unknown`` 组可以同时出现（历史行推断、新行按列、写了但认不出的记
    ``unknown``）。

    曾经是整表口径（``source_is_inferred`` 一把定全表）：只要有一行带真实
    列值，同表的 NULL 行就全部记 ``unknown``。历史行永远不会有真实值，于是
    字段开始写入的那天，既往数据被一次性作废 —— 这就是改成逐行的原因。
    """
    items = list(rows)
    grouped: dict[str, list] = {name: [] for name in SOURCE_ORDER}
    for row in items:
        grouped[normalise_source(row)].append(row)
    return [
        (name, grouped[name]) for name in SOURCE_ORDER if grouped[name]
    ]


def raw_action_value(row) -> str | None:
    """行里 ``raw_action`` 列的归一值；缺字段 / NULL / 认不出 → ``None``。

    只认 ``买入`` / ``持有`` / ``卖出`` 及英文别名（``canonical_action`` 同一
    口径）；比较宽松是有意的 —— 列由本仓库写入，出现别名说明数据脏了，能收
    就收，收不了再由调用方记 ``unknown``。
    """
    if not isinstance(row, Mapping) or "raw_action" not in row:
        return None
    return canonical_action(row.get("raw_action"))


def raw_action_is_inferred(row) -> bool:
    """这一行的原判是否只能靠 ``reasoning`` 推断（而不是从列里读出来）。

    ``raw_action`` **字段整个不存在**（老库没补列）、值为 NULL、空串 / 空白串
    时都是推断；列里只要有非空值（哪怕认不出，如 ``加仓``）就走列口径，记
    ``unknown``，不再拿 reasoning 猜 —— 「列里写了但看不懂」和「列里没有」是
    两回事，混在一起会掩盖数据问题。
    """
    if not isinstance(row, Mapping):
        return True
    if "raw_action" not in row:
        return True
    value = row.get("raw_action")
    if value is None:
        return True
    if isinstance(value, str) and not value.strip():
        return True
    return False


def infer_raw_action(row) -> str:
    """从 ``reasoning`` 反推模型原判（``买入`` / ``持有`` / ``卖出`` /
    ``unknown``）。

    规则与生产文案（``backend/engine/signal_history.py``）逐字对应：

    * ``［自动升级］`` + ``原结论「持有」`` → 模型原判``持有``（升成买入）；
    * ``［自动降级］`` + ``当前未持有该标的`` → 模型原判``卖出``（降成持有）；
    * ``［自动降级］`` + ``原结论「买入」`` → 模型原判``买入``（降成持有）；
    * 没有任何规则标记 → 原判 = 最终 ``action``（说明这一行没被改写）；
    * 有标记但对不上文案、或最终动作也认不出 → ``unknown``（不猜）。

    只认全角方括号 ``［］``：半角 ``[自动升级]`` 是别的模块的日志，不是这里的
    规则标记，出现时按「没有标记」处理。
    """
    if not isinstance(row, Mapping):
        return RAW_ACTION_UNKNOWN
    reasoning = row.get("reasoning")
    text = reasoning if isinstance(reasoning, str) else ""
    upgraded = RAW_ACTION_UPGRADE_MARK in text
    downgraded = RAW_ACTION_DOWNGRADE_MARK in text
    if upgraded and RAW_ACTION_UPGRADE_ORIGINAL in text:
        return "持有"
    if downgraded and RAW_ACTION_DOWNGRADE_UNHELD in text:
        return "卖出"
    if downgraded and RAW_ACTION_DOWNGRADE_ORIGINAL in text:
        return "买入"
    if upgraded or downgraded:
        return RAW_ACTION_UNKNOWN
    return canonical_action(row.get("action")) or RAW_ACTION_UNKNOWN


def normalise_raw_action(row, *, infer: bool | None = None) -> str:
    """把一行信号收成「模型原判」组名（固定取值见 ``RAW_ACTION_ORDER``）。

    ``infer=None``（默认）逐行自动判断：``raw_action`` 缺字段 / NULL / 空串
    才推断，其余走列口径。``infer=True`` 强制推断、``infer=False`` 强制读列
    （读不到就 ``unknown``），主要给纯函数测试和特殊调用方用。

    推断结果统一带 ``(推断)`` 后缀（含反推不出来的 ``unknown(推断)``）；列口径
    认不出的值记 ``unknown``，两者不会混。非 Mapping 的行记 ``unknown``。
    """
    if not isinstance(row, Mapping):
        return RAW_ACTION_UNKNOWN
    if infer is None:
        infer = raw_action_is_inferred(row)
    if infer:
        return infer_raw_action(row) + RAW_ACTION_INFERRED_SUFFIX
    return raw_action_value(row) or RAW_ACTION_UNKNOWN


def raw_action_groups(rows) -> list[tuple[str, list]]:
    """按模型原判分组：``[(组名, 行), ...]``，固定顺序、空组不出现。

    逐行判定（不是整表二选一），所以列口径组和 ``(推断)`` 组可以同时出现；
    每行只会进一个组，各组行数之和恒等于输入行数。
    """
    items = list(rows)
    grouped: dict[str, list] = {name: [] for name in RAW_ACTION_ORDER}
    for row in items:
        grouped[normalise_raw_action(row)].append(row)
    return [
        (name, grouped[name]) for name in RAW_ACTION_ORDER if grouped[name]
    ]


def regime_day(raw, record: Mapping | None = None) -> str:
    """取一行的**信号日**：``created_at`` 的前 10 个字符（``YYYY-MM-DD``）。

    只截前 10 位，不解析、不校验：坏日期交给 ``regime_as_of`` 自己兜（它返回
    「未知」，再由 ``make_regime_lookup`` 归到 ``unknown``）。行里**有**
    ``created_at`` 列（哪怕是 NULL / 空串）就以它为准，取不到就是空串；只有整
    列不存在时才退到 ``normalise_signal`` 归一后的 ``day``——真实库
    ``load_signals`` 只 SELECT ``created_at``，测试注入的行则常用 ``day``。
    """
    if isinstance(raw, Mapping) and "created_at" in raw:
        value = raw.get("created_at")
        return "" if value is None else str(value).strip()[:10]
    if isinstance(record, Mapping):
        day = record.get("day")
        return day if isinstance(day, str) else ""
    return ""


def make_regime_lookup():
    """返回 ``day -> 档位`` 的查询函数：每个信号日只真正判一次（dict 缓存）。

    ``market_regime`` 只有打开 ``--by-regime`` 时才 import（它会拉
    ``bar_store``）；导入失败 / ``regime_as_of`` 抛异常 / 返回非 dict /
    ``regime`` 取不到或不是 ``进攻`` / ``中性`` / ``防御`` 之一，一律返回
    ``unknown``，绝不向上抛。空信号日不调用判定，直接用缓存记 ``unknown``。
    """
    cache: dict[str, str] = {}
    module = None
    loaded = False

    def lookup(day) -> str:
        nonlocal module, loaded
        key = day.strip()[:10] if isinstance(day, str) else ""
        if key in cache:
            return cache[key]
        if not key:
            cache[key] = REGIME_UNKNOWN
            return REGIME_UNKNOWN
        if not loaded:
            loaded = True
            try:
                from backend.engine import market_regime
            except Exception:  # noqa: BLE001 - 缺模块只影响这一维，按 unknown
                market_regime = None
            module = market_regime
        regime = REGIME_UNKNOWN
        if module is not None:
            try:
                info = module.regime_as_of(key)
            except Exception:  # noqa: BLE001 - 单日判定失败只影响这一天
                info = None
            if isinstance(info, Mapping):
                value = info.get("regime")
                if isinstance(value, str) and value in REGIME_VALUES:
                    regime = value
        cache[key] = regime
        return regime

    return lookup


def regime_groups(records) -> list[tuple[str, list]]:
    """按大盘档位分组：``[(档位, 记录), ...]``，固定顺序、空组不出现。

    记录里必须已经有 ``regime`` 标记（``analyse`` 用 ``make_regime_lookup``
    打的）；缺标记 / 认不出的值一律记 ``unknown``，每行只进一个组，各组行数
    之和恒等于输入行数。
    """
    items = list(records)
    grouped: dict[str, list] = {name: [] for name in REGIME_ORDER}
    for record in items:
        regime = record.get("regime") if isinstance(record, Mapping) else None
        if regime not in REGIME_VALUES:
            regime = REGIME_UNKNOWN
        grouped[regime].append(record)
    return [(name, grouped[name]) for name in REGIME_ORDER if grouped[name]]


def risk_of(record) -> str:
    """一条记录的风控组名；缺 ``risk`` 标记 / 认不出的值一律 ``unknown``。"""
    value = record.get("risk") if isinstance(record, Mapping) else None
    return value if value in RISK_ORDER else RISK_UNKNOWN


def risk_groups(records) -> list[tuple[str, list]]:
    """按风控结果分组：``[(组名, 记录), ...]``，固定顺序、空组不出现。

    记录里必须已经有 ``risk`` 标记（``analyse`` 用 ``normalise_risk`` 打的）；
    缺标记 / 认不出的值一律记 ``unknown``，每行只进一个组，各组行数之和恒等于
    输入行数。
    """
    items = list(records)
    grouped: dict[str, list] = {name: [] for name in RISK_ORDER}
    for record in items:
        grouped[risk_of(record)].append(record)
    return [(name, grouped[name]) for name in RISK_ORDER if grouped[name]]


def type_of(record) -> str:
    """一条记录的资产类型组名；缺 ``type`` 标记 / 认不出的值一律 ``unknown``。"""
    value = record.get("type") if isinstance(record, Mapping) else None
    return value if value in TYPE_ORDER else TYPE_UNKNOWN


def type_groups(records) -> list[tuple[str, list]]:
    """按资产类型分组：``[(组名, 记录), ...]``，固定顺序、空组不出现。

    记录里必须已经有 ``type`` 标记（``analyse`` 用 ``normalise_type`` 打的）；
    缺标记 / 认不出的值一律记 ``unknown``。每行只进一个组，各组行数之和恒等于
    输入行数：``etf_sector`` → ``etf_broad`` → ``etf_strategy`` → ``stock``
    → ``unknown``。缺列 / 整列 NULL 时全部落在 ``unknown``，不报错。
    """
    items = list(records)
    grouped: dict[str, list] = {name: [] for name in TYPE_ORDER}
    for record in items:
        grouped[type_of(record)].append(record)
    return [(name, grouped[name]) for name in TYPE_ORDER if grouped[name]]


def context_of(record) -> str:
    """一条记录的档位注入组名；缺 ``context`` 标记 / 认不出的值一律 ``未知``。"""
    value = record.get("context") if isinstance(record, Mapping) else None
    return value if value in CONTEXT_ORDER else CONTEXT_UNKNOWN


def context_groups(records) -> list[tuple[str, list]]:
    """按档位注入分组：``[(组名, 记录), ...]``，固定顺序、空组不出现。

    记录里一般已经有 ``analyse`` 打好的 ``context`` 标记（与 ``--by-type``
    同一路径）；直接拿 ``load_signals`` 的原始行调用时，这里会就地补打
    ``record["context"] = normalise_context(record.get("market_context"))``
    —— 所以「老库缺列 → 全部落未知」在纯函数层也成立（缺列时 ``get`` 返回
    ``None``，归一成「未知」，不报错）。

    每行只进一个组，各组行数之和恒等于输入行数；组顺序固定为
    给了 → 没给 → 未知。非 ``dict`` 的行（例如只读的 Mapping）打不了标记，
    缺 ``context`` 时按「未知」计入。
    """
    items = list(records)
    grouped: dict[str, list] = {name: [] for name in CONTEXT_ORDER}
    for record in items:
        if isinstance(record, dict) and "context" not in record:
            record["context"] = normalise_context(record.get("market_context"))
        grouped[context_of(record)].append(record)
    return [(name, grouped[name]) for name in CONTEXT_ORDER if grouped[name]]


def normalise_signal(raw) -> dict | None:
    """把一行 signals 记录收成 ``{day, code, action, confidence, kind}``。

    日期优先取 ``day``（注入的测试数据常用），没有再取 ``created_at`` 的前
    10 位；取不到日期 / 代码 / 动作的行直接丢掉，confidence 缺失按 0。
    ``analysis_kind`` 缺失 / 非法时 ``kind`` 记 ``unknown``（归一规则见
    ``normalise_kind``），所以缺列的历史数据照常参与统计。
    """
    if not isinstance(raw, Mapping):
        return None
    day = _iso_day(raw.get("day"))
    if day is None:
        day = _iso_day(raw.get("created_at"))
    if day is None:
        return None

    code_value = raw.get("stock_code")
    if code_value is None or not str(code_value).strip():
        code_value = raw.get("code")
    if code_value is None:
        return None
    code = str(code_value).strip()
    if not code:
        return None

    action = canonical_action(raw.get("action"))
    if action is None:
        return None

    confidence = _num(raw.get("confidence"))
    if confidence is None:
        confidence = 0.0
    return {
        "day": day,
        "code": code,
        "action": action,
        "confidence": confidence,
        "kind": normalise_kind(raw.get("analysis_kind")),
    }


def normalise_score(value) -> float | None:
    """把 ``signals.candidate_score`` 收成有限浮点；不合格返回 ``None``。

    只认真正的 ``int`` / ``float``：``bool``（``True``/``False`` 是整数的子类，
    但显然不是分数）、``None``、NaN、±inf、字符串都算「缺」。字符串不转数字是
    有意的 —— 分数列是 REAL，读到字符串说明数据脏了，宁可记缺也不要猜。
    """
    if isinstance(value, bool):
        return None
    if not isinstance(value, (int, float)):
        return None
    number = float(value)
    if not math.isfinite(number):
        return None
    return number


def normalise_price(value) -> float | None:
    """把 ``signals.candidate_price`` 收成正的有限浮点；不合格返回 ``None``。

    与 ``capital_scan.candidate_price`` 同口径：只认真正的 ``int`` / ``float``
    （``bool`` 排除 —— ``True`` 不是 1 元），且必须 ``> 0`` 且有限。``None`` /
    字符串 / ``0`` / 负数 / NaN / ±inf 一律算「没有价格」：构成段把这类行排除
    出可买比例的分母，而不是当成 0 元「免费买得起」。
    """
    if isinstance(value, bool):
        return None
    if not isinstance(value, (int, float)):
        return None
    number = float(value)
    if not math.isfinite(number) or number <= 0:
        return None
    return number


def filter_by_action(rows, action: str | None):
    """只保留动作等于 ``action`` 的原始信号行；``action`` 为 ``None`` 原样返回。

    这是 ``--action`` 的唯一过滤点，必须在 ``analyse()`` **之前**调用一次：
    ``analyse`` 内部的主表、置信度分位、同日 IC、``--stability`` 与
    ``--by-source`` 分组全都从这同一批行派生，所以只过滤这一次就自动同口径。

    行里的动作用 ``canonical_action`` 归一（与 ``normalise_signal`` 同一口径），
    所以 ``buy`` / ``BUY`` 这类别名也能命中；无法归一的行直接丢掉 —— 它们
    本来也会被 ``normalise_signal`` 丢弃。``action`` 应是 ``买入`` / ``持有`` /
    ``卖出`` 之一（CLI 由 ``choices`` 保证），给别的值只会得到空结果，不会
    静默退化成「不过滤」。
    """
    if action is None:
        return list(rows)
    return [
        row
        for row in rows
        if isinstance(row, Mapping)
        and canonical_action(row.get("action")) == action
    ]


def is_failure_row(row) -> bool:
    """这一行是不是「分析失败」占位行（``reasoning`` 以 ``分析异常`` 开头）。

    生产库 ``signals`` 里的失败占位行长这样：``action=持有``、
    ``confidence=0.0``、``reasoning`` 以 ``分析异常`` 开头、
    ``reject_reason='分析失败，禁止作为交易建议'``。它们不是决策，旧口径却把
    它们当成「持有 + 低置信度」记进每一张表，所以默认要剔掉。

    判据**只有 ``reasoning`` 一处**：

    * 必须是 ``str``，且 ``lstrip()`` 之后以 ``FAILURE_PREFIX`` 开头 —— 前置
      空白 / 换行（``"\\n  分析异常：..."``）也算，前缀后接什么内容都算；
    * 刻意**不看** ``confidence == 0``：正常给分也可能正好是 0，拿它当判据会
      误伤真决策；
    * ``None`` / 非 ``Mapping``（数字、字符串、列表、``object()``…）/ 缺
      ``reasoning`` 键 / ``reasoning`` 不是字符串 / 空串一律 ``False``，
      绝不抛异常 —— 脏行交给下游的归一逻辑去丢。
    """
    if not isinstance(row, Mapping):
        return False
    reasoning = row.get("reasoning")
    if not isinstance(reasoning, str):
        return False
    return reasoning.lstrip().startswith(FAILURE_PREFIX)


def split_failures(rows) -> tuple[list, list]:
    """把行拆成 ``(kept, failures)``：两边都保持原顺序，不重排不去重。

    ``failures`` 是 ``is_failure_row`` 判真的原始行（供调用方计数 / 排查），
    ``kept`` 是其余全部行。非 ``Mapping`` 的行无从判断，按「不是失败行」放进
    ``kept`` —— 与 ``filter_by_action`` 的「看不懂就原样放过」一致，让下游的
    ``normalise_signal`` 自己去丢弃。

    这是默认口径的唯一过滤点：``main()`` 取数之后、``--action`` 与
    ``analyse()`` 之前调一次，后面的主表 / IC / 分位 / 稳定性 / 所有
    ``--by-*`` 分组就都只看到 ``kept``。``analyse()`` 不重复判，避免
    ``--include-failures`` 时被这里二次过滤。
    """
    kept: list = []
    failures: list = []
    for row in rows or ():
        if is_failure_row(row):
            failures.append(row)
        else:
            kept.append(row)
    return kept, failures


# ---------------------------------------------------------------------------
# 统计原语（全部可注入假数据，测试直接调用）
# ---------------------------------------------------------------------------

def summarise(values: Iterable[float]) -> dict:
    """收益序列的 n / 均值 / 中位 / 胜率（>0 占比，百分数）。"""
    items = [float(value) for value in values if value is not None]
    if not items:
        return {"n": 0, "mean": None, "median": None, "win_rate": None}
    return {
        "n": len(items),
        "mean": _round(fmean(items), 2),
        "median": _round(median(items), 2),
        "win_rate": _round(sum(1 for value in items if value > 0) / len(items) * 100.0, 1),
    }


def score_summary(records) -> dict | None:
    """来源组内 ``candidate_score`` 的 n / 均值 / 中位 / 缺失数。

    分组记录优先取 ``score``（``analyse`` 按 ``normalise_score`` 打好的归一
    值）；直接调用时也认原始 ``candidate_score``。有效分数按 4 位小数取整
    （分数本身通常 4 位，2 位会把 0.6394 和 0.6398 抹成同一个数）。
    一个有效分数都没有 → ``None``（文本写「分数 无可用值」，JSON 写 ``null``）；
    ``missing`` 是组内「有行但没有有效分数」的行数。
    """
    items = list(records)
    values: list[float] = []
    for record in items:
        if not isinstance(record, Mapping):
            continue
        if "score" in record:
            number = normalise_score(record.get("score"))
        else:
            number = normalise_score(record.get("candidate_score"))
        if number is None:
            continue
        values.append(number)
    if not values:
        return None
    return {
        "mean": _round(fmean(values), SOURCE_SCORE_DIGITS),
        "median": _round(median(values), SOURCE_SCORE_DIGITS),
        "n": len(values),
        "missing": len(items) - len(values),
    }


def _metric(values: Iterable[float]) -> dict:
    """IC 序列：n 个有定义的 IC、均值/中位、>0 的天数。"""
    items = [float(value) for value in values if value is not None]
    if not items:
        return {"n": 0, "mean": None, "median": None, "positive": 0}
    return {
        "n": len(items),
        "mean": _round(fmean(items), 3),
        "median": _round(median(items), 3),
        "positive": sum(1 for value in items if value > 0),
    }


def observations(records, series_for, bench, horizon: int) -> list[dict]:
    """给每个信号补上个股 n 日收益和（有基准时的）超额，算不出的丢掉。"""
    result: list[dict] = []
    for record in records:
        series = _fetch_series(series_for, record["code"])
        if series is None:
            continue
        ret = forward_return(series[0], series[1], record["day"], horizon)
        if ret is None:
            continue
        excess = None
        if bench is not None:
            bench_ret = forward_return(bench[0], bench[1], record["day"], horizon)
            if bench_ret is not None:
                excess = _round(ret - bench_ret, 6)
        result.append({**record, "ret": ret, "excess": excess})
    return result


def _closes_by_day(raw) -> dict | None:
    """把取数器的返回压成 ``{YYYY-MM-DD: 收盘}``；坏形状 / 空数据返回 ``None``。

    认三种形状：``{日期: 收盘}``（``pool_returns`` 的契约形状）、``(dates,
    closes)`` 二元组 / ``{"dates", "closes"}`` 映射、以及 ``bar_store`` 的
    DataFrame（``_series_pair`` 的鸭子类型分支，不 import pandas）。
    """
    if isinstance(raw, Mapping) and not ("dates" in raw or "closes" in raw):
        pairs = list(raw.items())
    else:
        series = _series_pair(raw)
        if series is None:
            return None
        pairs = list(zip(series[0], series[1]))
    closes: dict[str, float] = {}
    for day, close in pairs:
        iso = _iso_day(day)
        price = _price(close)
        if iso is not None and price is not None:
            closes[iso] = price
    return closes or None


def pool_mean(pool_means, day, horizon) -> float | None:
    """``pool_returns`` 里的 ``(day, horizon)`` 等权均值；缺 / 坏值返回 ``None``。"""
    if not isinstance(pool_means, Mapping):
        return None
    by_day = pool_means.get(day)
    if not isinstance(by_day, Mapping):
        return None
    value = by_day.get(horizon)
    if value is None:
        value = by_day.get(str(horizon))
    return _num(value)


def _last_calendar_day(calendar) -> str | None:
    """日历里最后一个有效交易日（ISO 字符串）；空 / 坏日历返回 ``None``。"""
    last = None
    try:
        for day in calendar or ():
            iso = _iso_day(day)
            if iso is not None and (last is None or iso > last):
                last = iso
    except TypeError:
        return None
    return last


def _calendar_index(calendar) -> tuple[dict[str, int], int]:
    """``(day -> 位置, 日历长度)``；同一交易日重复出现时取第一次的位置。

    位置与 ``forward_return`` 的 ``entry + horizon < len(dates)`` 同一坐标系
    （含 ``None`` 占位），所以长度用原始序列长度而不是有效日个数。
    """
    positions: dict[str, int] = {}
    length = 0
    try:
        for position, day in enumerate(calendar or ()):
            length = position + 1
            iso = _iso_day(day)
            if iso is not None and iso not in positions:
                positions[iso] = position
    except TypeError:
        return {}, 0
    return positions, length


def pool_unmatched_split(
    records,
    pool_means,
    horizons,
    calendar=None,
) -> tuple[int, int]:
    """把 pool 的未配平信号拆成 ``(out_of_range, no_pool)``，两段之和 = 未配平数。

    逐条信号看**全部**周期：至少一个周期配上了池子均值就不算未配平（与
    ``analyse`` 的 ``pool_unmatched`` 同口径）。一个都没配上时：

    * ``out_of_range``：所有周期的出场日都越界 —— 信号日在日历里但其后不足
      ``horizon`` 个交易日，或者信号日整个晚于日历末日（冻结快照没补到）；
    * ``no_pool``：至少一个周期的窗口在范围内（含信号日是范围内的非交易日），
      但当天没有池子均值（筛选文档缺失 / 可用候选 <5 只）。

    没有日历（取数失败、测试直接喂 dict）时判断不了窗口，全部记 ``no_pool``。
    """
    positions, length = _calendar_index(calendar)
    if not positions:
        # 没有日历（取数失败、或调用方直接喂一个普通 dict）：判不出窗口边界，
        # 只能按「所有周期都没有池子均值」记 no_pool —— 已经配上的信号不能算未配平。
        unmatched = sum(
            1
            for record in records
            if all(pool_mean(pool_means, record["day"], h) is None for h in horizons)
        )
        return 0, unmatched
    first_day = min(positions)
    last_day = max(positions)
    out_of_range = 0
    no_pool = 0
    for record in records:
        day = record["day"]
        in_range = False
        matched = False
        for horizon in horizons:
            if pool_mean(pool_means, day, horizon) is not None:
                matched = True
                break
            position = positions.get(day)
            if position is not None and position + horizon < length:
                in_range = True
        if matched:
            continue
        if in_range:
            no_pool += 1
        elif day in positions:
            # 在交易日历里，但该日之后不足 horizon 个交易日：窗口还没走完。
            out_of_range += 1
        elif first_day <= day <= last_day:
            # 范围内的非交易日（周末/节假日）：当天本来就没有池子。
            no_pool += 1
        else:
            # 早于日历首日或晚于末日：日历覆盖不到，按「未到期」算。
            out_of_range += 1
    return out_of_range, no_pool


class PoolMeans(dict):
    """``pool_returns`` 的结果 + 建日历用的集合名 / 日历本体。

    dict 语义完全不变（``== {}`` / ``== {day: {horizon: 均值}}`` 照旧可比）；
    ``calendar`` 供 :func:`analyse` 把未配平拆成「未到期 / 池子缺失」，
    ``collection`` / ``last_day`` 供文本注明取数集合与截止日。取数失败时是
    一个带 ``collection``、空日历的空 dict。
    """

    def __init__(self, means=None, *, collection=None, calendar=None):
        super().__init__(means or {})
        self.collection = collection
        self.calendar = tuple(calendar or ())
        self.last_day = _last_calendar_day(self.calendar)


def pool_returns(documents, series_for, calendar, horizons) -> dict:
    """``{day: {horizon: 等权均值}}``（百分数；池子不足 ``MIN_POOL_SIZE`` 的日子不计）。

    Args:
        documents: 可迭代的筛选文档 dict（有 ``date`` / ``trade_date`` 与
            ``candidates`` 列表，每个 candidate 有 ``code`` 或 ``stock_code``）。
        series_for: ``code -> {日期: 收盘}``（也认 ``(dates, closes)`` / DataFrame）。
        calendar: 升序交易日字符串列表（出场日按它定位）。
        horizons: 周期元组。

    规则（与 ``recommendation_review`` 的池内口径一致）：

    * 收益 = ``day`` 收盘 → ``day`` 之后第 n 个交易日收盘；**返回值是百分数，
      与 ``forward_return`` 同量纲**（6 只平均 +4% 返回 ``4.0``，不是 ``0.04``），
      所以 ``ret - 池子均值`` 直接就是 pp；
    * 同一天里，某个候选取不到收益 → 该候选不进这一天该周期的均值；
    * 某天某周期可用候选数 < ``MIN_POOL_SIZE`` → 该 ``(day, horizon)`` 不出现；
    * 文档日期不在 ``calendar`` 里 → 跳过该文档（定位不了出场日）；
    * 同一天出现多份文档 → **先出现的那份为准**，后一份整体忽略（不合并、不
      覆盖：合并会让重复条目暗中加权，覆盖会把结果绑在迭代顺序上）；先出现的
      那份没有可用 ``candidates`` 时，这一天就没有池子。

    纯函数：不抛异常、不做 IO、不做网络；``documents`` 为空返回 ``{}``。
    """
    result: dict[str, dict[int, float]] = {}
    try:
        days = [_iso_day(item) for item in calendar or ()]
    except TypeError:
        return result
    position_of: dict[str, int] = {}
    for position, day in enumerate(days):
        if day is not None and day not in position_of:
            position_of[day] = position
    if not position_of:
        return result
    try:
        raw_periods = list(horizons or ())
    except TypeError:
        return result
    periods: list[int] = []
    for value in raw_periods:
        try:
            period = int(value)
        except (TypeError, ValueError):
            continue
        if period >= 1 and period not in periods:
            periods.append(period)
    if not periods:
        return result

    try:
        pools: dict[str, list] = {}
        for document in documents or ():
            if not isinstance(document, Mapping):
                continue
            day = None
            for key in ("date", "trade_date"):
                day = _iso_day(document.get(key))
                if day is not None:
                    break
            if day is None or day not in position_of or day in pools:
                continue
            candidates = document.get("candidates")
            if not isinstance(candidates, (list, tuple)):
                # 先出现的那份为准：它的 candidates 不可用，这一天就没有池子。
                pools[day] = []
                continue
            pools[day] = [row for row in candidates if isinstance(row, Mapping)]

        closes_cache: dict[str, dict | None] = {}

        def closes_of(code) -> dict | None:
            key = str(code).strip()
            if key not in closes_cache:
                try:
                    closes_cache[key] = _closes_by_day(series_for(key))
                except Exception:  # noqa: BLE001 - 单只取数失败只影响这一只
                    closes_cache[key] = None
            return closes_cache[key]

        for day, candidates in pools.items():
            position = position_of[day]
            for period in periods:
                exit_position = position + period
                if exit_position >= len(days):
                    continue
                exit_day = days[exit_position]
                if exit_day is None:
                    continue
                values: list[float] = []
                for candidate in candidates:
                    code = candidate.get("code")
                    if code is None:
                        code = candidate.get("stock_code")
                    if code is None or not str(code).strip():
                        continue
                    closes = closes_of(code)
                    if not closes:
                        continue
                    entry = _price(closes.get(day))
                    exit_price = _price(closes.get(exit_day))
                    if entry is None or exit_price is None:
                        continue
                    values.append((exit_price - entry) / entry * 100.0)
                if len(values) >= MIN_POOL_SIZE:
                    result.setdefault(day, {})[period] = _round(fmean(values), 6)
    except Exception:  # noqa: BLE001 - 只读分析器：池子坏数据不能把调用方打崩
        return result
    return result


def tier_rows(items: list[dict]) -> list[dict]:
    """按动作分层的原始收益表（固定 买入/持有/卖出 三行）。"""
    rows: list[dict] = []
    for action in ACTION_ORDER:
        stats = summarise(
            item["ret"] for item in items if item["action"] == action
        )
        rows.append(
            {
                "action": action,
                "ordinal": ACTION_ORDINAL[action],
                "n": stats["n"],
                "mean": stats["mean"],
                "median": stats["median"],
                "win_rate": stats["win_rate"],
            }
        )
    return rows


def _excess_value(item: dict):
    """分组 / 主报表口径的超额值：dual 模式优先池内值，否则就是 ``excess``。

    ``--dual-bench`` 下 ``item["excess"]`` 被换成指数超额（给
    :func:`index_excess_summary` 用），池内超额另存 ``item["pool_excess"]``。
    主报表的超额表、``--by-kind`` 与分组块的「池内超额」行都必须继续用池内
    口径，所以统一从这里取值；非 dual 模式没有 ``pool_excess`` 键，行为与
    旧版完全一致。
    """
    if "pool_excess" in item:
        return item["pool_excess"]
    # .get：汇总函数可能被喂进没有 excess 键的字典（测试里的纯函数直调）。
    return item.get("excess")


def excess_rows(items: list[dict]) -> list[dict]:
    """按动作分层的基准超额（pp）；没有超额的行不计入。"""
    rows: list[dict] = []
    for action in ACTION_ORDER:
        stats = summarise(
            _excess_value(item)
            for item in items
            if item["action"] == action and _excess_value(item) is not None
        )
        rows.append(
            {
                "action": action,
                "ordinal": ACTION_ORDINAL[action],
                "n": stats["n"],
                "mean": stats["mean"],
                "median": stats["median"],
                "win_rate": stats["win_rate"],
            }
        )
    return rows


def pool_excess_summary(items: list[dict]) -> dict | None:
    """一组观测的**池内超额**汇总，供 ``--bench pool`` 的分组行使用。

    口径与 ``summary`` 完全相同（``summarise``），只是值取
    :func:`_excess_value`（非 dual 模式就是 ``item["excess"]`` = 个股收益 −
    同日候选池等权收益，pp；dual 模式改取 ``item["pool_excess"]``）；没配上
    池子的观测（值为 ``None``）不计入。一条都没有时返回 ``None`` 而不是零
    汇总 —— 文本要印 ``n/a``，把「没有观测」说成「均值 0、胜率 0%」是编数据。
    """
    values = [
        _excess_value(item)
        for item in items
        if isinstance(item, dict) and _excess_value(item) is not None
    ]
    return summarise(values) if values else None


def index_excess_summary(items: list[dict]) -> dict | None:
    """一组观测的**指数超额**汇总，供 ``--dual-bench`` 的「指数超额」行使用。

    与 :func:`pool_excess_summary` 同构（同一个 ``summarise``、同样「一条都
    没有就返回 ``None``」而不是零汇总），只是数据源固定为 ``item["excess"]``：
    只有 dual 模式下它才是个股收益 − 沪深300 同期收益（pp），非 dual 的 pool
    模式里它是池内超额，所以调用方只在 dual 时调用。

    比 pool 版多一道数值过滤：``None`` / 非数值 / NaN / inf 一律跳过，避免
    一条脏值把整行算成 nan，或让 ``json.dumps(allow_nan=False)`` 直接崩掉。
    """
    values = [
        float(item["excess"])
        for item in items
        if isinstance(item, dict)
        and isinstance(item.get("excess"), (int, float))
        and not isinstance(item.get("excess"), bool)
        and math.isfinite(float(item["excess"]))
    ]
    return summarise(values) if values else None


def attach_pool_excess(
    section: dict, items: list[dict], pool: bool
) -> dict:
    """pool 模式下给分组 section 追加 ``pool_excess``，并原样返回 section。

    只在 pool 模式落键是硬要求：``--bench index``（默认）下分组 section 的键
    与键序必须与旧版逐字节一致，所以这里连键都不出现。
    """
    if pool:
        section[POOL_EXCESS_KEY] = pool_excess_summary(items)
    return section


def attach_index_excess(section: dict, items: list[dict]) -> dict:
    """dual 模式下给分组 section 追加 ``index_excess``（仅在有数据时）。

    调用方只在 ``--dual-bench`` + ``--bench pool`` 时调用，并且必须放在
    :func:`attach_pool_excess` **之前** —— 这样 JSON 里 ``index_excess``
    紧挨在 ``pool_excess`` 前面。组内一条有效指数超额都没有时不落键（文本
    仍由渲染层按 dual 标志印「指数超额 n/a」），避免在 JSON 里塞一个没有
    信息量的 null。
    """
    stats = index_excess_summary(items)
    if stats is not None:
        section[INDEX_EXCESS_KEY] = stats
    return section


def cross_section_ic(items: list[dict]) -> dict:
    """同日横截面 rank IC。

    ``sections`` 是「单日 >= MIN_CROSS_SECTION 条」的截面天数；``days`` 是
    置信度 IC 真正有定义的「有效天」（与 42.2 的 C 表一致，也等于
    ``confidence.n``）。动作 IC 有定义的天数可能更少，见 ``action.n``。

    第三个排序变量是**分数**（``signals.candidate_score``，``analyse`` 已归
    一到 ``score`` 键）：只有有限数字的行进入这一列的 IC，缺分数 / 脏值的行
    只从分数里剔除，不影响置信度 / 动作两列。三个变量都没有有定义的 IC 时
    不追加 ``score`` 键，保持旧结构。
    """
    by_day: dict[str, list[dict]] = defaultdict(list)
    for item in items:
        by_day[item["day"]].append(item)

    sections = [
        group for group in by_day.values()
        if len(group) >= MIN_CROSS_SECTION
    ]
    confidence_ics: list[float] = []
    action_ics: list[float] = []
    score_ics: list[float] = []
    for group in sections:
        returns = [item["ret"] for item in group]
        confidence_ic = _spearman(
            [item["confidence"] for item in group], returns
        )
        if confidence_ic is not None:
            confidence_ics.append(confidence_ic)
        action_ic = _spearman(
            [ACTION_ORDINAL[item["action"]] for item in group], returns
        )
        if action_ic is not None:
            action_ics.append(action_ic)
        # 分数逐行过滤：缺分数的行不参与分数 IC，但仍在上面两列的样本里。
        # 截面门槛对分数同样成立：一个只有 3 行有分数的日子，它的分数 IC
        # 不该和 15 行的日子混在一起（2026-11-19 实测：按整组门槛算 1 日
        # −0.073，按有分数的行单独设门槛算 −0.185，后者才是同口径）。
        scored = [
            item for item in group
            if normalise_score(item.get("score")) is not None
        ]
        if len(scored) < MIN_CROSS_SECTION:
            continue
        score_ic = _spearman(
            [normalise_score(item.get("score")) for item in scored],
            [item["ret"] for item in scored],
        )
        if score_ic is not None:
            score_ics.append(score_ic)

    result = {
        "min_obs": MIN_CROSS_SECTION,
        "sections": len(sections),
        "days": len(confidence_ics),
        "confidence": _metric(confidence_ics),
        "action": _metric(action_ics),
    }
    score_metric = _metric(score_ics)
    # 全空（无截面 / 三列都没有有定义的 IC）时维持旧结构；只要任一变量有
    # 数据，score 就作为第三行追加在 action 之后。
    if (
        score_metric["n"]
        or result["confidence"]["n"]
        or result["action"]["n"]
    ):
        result[IC_SCORE_KEY] = score_metric
    return result


def _month_of(item: Mapping) -> str:
    """取 ``day[:7]``；不是合法 ``YYYY-MM`` 时归 ``unknown``。"""
    day = item.get("day")
    if isinstance(day, str) and len(day) >= 7:
        head = day[:7]
        if (
            head[4] == "-"
            and head[:4].isdigit()
            and head[5:7].isdigit()
            and 1 <= int(head[5:7]) <= 12
        ):
            return head
    return MONTHLY_UNKNOWN


def monthly_ic(
    items: Iterable[Mapping], *, metric_keys=None
) -> dict:
    """按月切分同日横截面 rank IC。

    输入与 :func:`cross_section_ic` 同构：每项至少含 ``day`` / ``ret`` /
    ``confidence`` / ``action``（``score`` 可选）。先按 ``day[:7]``（即
    ``YYYY-MM``）分月，再对每个月单独调用 ``cross_section_ic``，所以每月内部
    仍按「单日 >= 5 条」筛截面。

    返回 ``{"months": [...], "note": "..."}``；``months`` 按时间升序，每项为
    ``{"month": "2026-06", "sections": 5, "metrics": {...}}``。``sections`` 是
    该月有效截面天数；``metrics`` 默认含 ``score`` / ``confidence`` /
    ``action`` 三个指标（每项是 ``_metric`` 的完整结果，空指标 ``n=0``、
    ``mean=None``）。即使某月一个有效截面都没有，该月条目也会保留，用于区分
    「没数据」和「被跳过」。空输入返回 ``{"months": [], "note": ...}``。

    脏 ``day`` 的处理：``None`` / 非字符串 / ``day[:7]`` 不是合法 ``YYYY-MM``
    （含月份 00 或 13+）的条目统一归入 ``unknown`` 月，排在所有真实月份之后；
    非 Mapping 条目直接跳过（它连一条信号都不算）。``metric_keys`` 可覆盖要
    输出的指标及其顺序；未知指标给空指标。

    ``items`` 里的每项仍需带 ``cross_section_ic`` 需要的 ``ret`` /
    ``confidence`` / ``action`` 键，否则（与直接调用 ``cross_section_ic``
    一样）会抛 ``KeyError``；本函数只兜 ``day`` 的脏值。
    """
    if metric_keys is None:
        keys = MONTHLY_METRIC_KEYS
    elif isinstance(metric_keys, str):
        keys = (metric_keys,)
    else:
        keys = tuple(metric_keys)

    grouped: dict[str, list[Mapping]] = defaultdict(list)
    for item in items or ():
        if not isinstance(item, Mapping):
            continue
        grouped[_month_of(item)].append(item)

    real_months = sorted(
        month for month in grouped if month != MONTHLY_UNKNOWN
    )
    order = real_months
    if MONTHLY_UNKNOWN in grouped:
        order.append(MONTHLY_UNKNOWN)

    months: list[dict] = []
    for month in order:
        section = cross_section_ic(list(grouped[month]))
        metrics: dict[str, dict] = {}
        for key in keys:
            metric = section.get(key)
            metrics[key] = (
                dict(metric) if isinstance(metric, Mapping) else _metric(())
            )
        months.append(
            {
                "month": month,
                "sections": section["sections"],
                "metrics": metrics,
            }
        )
    return {"months": months, "note": MONTHLY_NOTE}


def confidence_buckets(items: list[dict]) -> list[dict]:
    """置信度分位 → 同日 demean 收益；固定四档，空档也保留。"""
    by_day: dict[str, list[float]] = defaultdict(list)
    for item in items:
        by_day[item["day"]].append(item["ret"])
    day_means = {
        day: fmean(returns) for day, returns in by_day.items()
    }

    groups: list[list[float]] = [[] for _ in BUCKETS]
    for item in items:
        index = bucket_index(item["confidence"])
        groups[index].append(item["ret"] - day_means[item["day"]])

    rows: list[dict] = []
    for (label, low, high), values in zip(BUCKETS, groups):
        stats = summarise(values)
        rows.append(
            {
                "bucket": label,
                "low": low,
                "high": high,
                "n": stats["n"],
                "mean": stats["mean"],
                "median": stats["median"],
                "win_rate": stats["win_rate"],
            }
        )
    return rows


def action_sequences(records) -> dict[str, list[str]]:
    """按 ``code`` 分组、按 ``day`` 升序排好的动作序列。

    同一天有多条信号时用**输入顺序**作次级键（真实数据就是 SQL 的
    ``ORDER BY created_at, id``），所以结果是稳定的、可复现的。
    """
    grouped: dict[str, list[tuple[str, int, str]]] = defaultdict(list)
    for position, record in enumerate(records):
        grouped[record["code"]].append(
            (record["day"], position, record["action"])
        )
    sequences: dict[str, list[str]] = {}
    for code, entries in grouped.items():
        entries.sort(key=lambda item: (item[0], item[1]))
        sequences[code] = [action for _day, _position, action in entries]
    return sequences


def sequence_stability(actions) -> dict:
    """单条动作序列的 ``signals / flips / runs / mean_run``。

    ``flips`` 数的是「相邻两项动作不同」的次数（线性相邻对，不首尾相接）；
    ``runs`` 是连续同向段数（非空序列 = ``flips + 1``）；``mean_run`` 是
    序列长度 / 段数，空序列给 ``None``。
    """
    items = list(actions)
    length = len(items)
    if not length:
        return {"signals": 0, "flips": 0, "runs": 0, "mean_run": None}
    flips = sum(1 for left, right in zip(items, items[1:]) if left != right)
    runs = flips + 1
    return {
        "signals": length,
        "flips": flips,
        "runs": runs,
        "mean_run": _round(length / runs, 2),
    }


def stability_stats(records) -> dict:
    """跨 ``code`` 汇总的稳定性：``mean_run`` 用总长度 / 总段数。"""
    sequences = action_sequences(records)
    total_signals = 0
    total_flips = 0
    total_runs = 0
    for actions in sequences.values():
        stats = sequence_stability(actions)
        total_signals += stats["signals"]
        total_flips += stats["flips"]
        total_runs += stats["runs"]
    return {
        "signals": total_signals,
        "sequences": len(sequences),
        "flips": total_flips,
        "runs": total_runs,
        "mean_run": (
            _round(total_signals / total_runs, 2) if total_runs else None
        ),
    }


def stability_report(records) -> dict:
    """``--stability`` 的报告块：全样本 + 只列出现过的 kind 桶。

    ``by_kind`` 按 ``deep`` / ``fast`` / ``unknown`` 排序，只保留至少有一条
    信号的桶；``analysis_kind`` 缺列时全部记录都是 ``unknown``，于是这里只剩
    一行 ``unknown``（与「全样本」并列），不会出现 deep/fast 的空行。
    """
    items = list(records)
    by_kind: list[dict] = []
    for kind in KIND_ORDER:
        subset = [
            record for record in items
            if normalise_kind(record.get("kind")) == kind
        ]
        if not subset:
            continue
        row = {"kind": kind}
        row.update(stability_stats(subset))
        by_kind.append(row)
    return {"overall": stability_stats(items), "by_kind": by_kind}


def kind_report(
    records,
    items_by_horizon: dict[int, list[dict]],
    horizons,
    benchmark_available: bool,
) -> dict:
    """``--by-kind`` 的报告块：三个固定桶各自的 n + 动作分层均值 / 超额。

    ``n`` 是归一到该桶的**信号行数**（不看 K 线），所以三桶之和等于
    ``rows``；``horizons`` 里的 ``observations`` / ``tiers`` / ``excess``
    与主报表同口径，只对桶内观测重算，不重复算 IC / 置信度分位。
    """
    buckets: list[dict] = []
    for kind in KIND_ORDER:
        subset = [
            record for record in records if record["kind"] == kind
        ]
        sections: list[dict] = []
        for horizon in horizons:
            items = [
                item for item in items_by_horizon[horizon]
                if item["kind"] == kind
            ]
            sections.append(
                {
                    "horizon": horizon,
                    "observations": len(items),
                    "tiers": tier_rows(items),
                    "excess": {
                        "available": benchmark_available,
                        "rows": excess_rows(items),
                    },
                }
            )
        buckets.append(
            {"kind": kind, "n": len(subset), "horizons": sections}
        )
    return {"buckets": buckets, "note": KIND_NOTE}


def is_small_sample(bucket) -> bool:
    """组内所有周期的 ``observations`` 最小值 < ``SMALL_SAMPLE_MIN``。

    没有周期（组里全是取不到 K 线的行）视为 0，同样算小样本：一行都没被验证
    过的组，比「验证了 3 条」更不该下结论。
    """
    sections = bucket.get("horizons") or []
    if not sections:
        return True
    return min(section["observations"] for section in sections) < SMALL_SAMPLE_MIN


def source_report(
    records,
    items_by_horizon: dict[int, list[dict]],
    horizons,
    benchmark_available: bool,
    pool: bool = False,
    dual: bool = False,
) -> dict:
    """``--by-source`` 的报告块：每组每 horizon 的观测数 / 汇总 / 分层 / 超额。

    ``records`` 必须是 ``analyse`` 里已经打好 ``source`` 标记的记录
    （``items_by_horizon`` 的观测继承了同一个键）。``n`` 是归到该组的**信号行数**（不看 K 线），
    各组之和等于 ``rows``；``summary`` 是组内全部动作的有效观测汇总（文本
    那一行的均值 / 胜率就取它），``tiers`` / ``excess`` 与主报表同口径。
    ``inferred`` 表示至少有一组是推断出来的（与 ``--by-raw-action`` 同口径；
    整表都按列读到时为 ``False``，空块也为 ``False``）。逐行口径下同一张表
    可能既有列口径组又有 ``(推断)`` 组。

    分数分布与 ``small_sample`` 只在**至少一组有有效分数**时才追加：老库没有
    ``candidate_score`` 列（或整列 NULL）时 ``score`` / ``small_sample`` /
    ``small_sample_min`` 三个键都不出现，JSON 与旧版逐字节一致。

    ``pool`` 为真（``--bench pool``）时每个 section 末尾多一个 ``pool_excess``
    —— 组内**全部动作**的池内超额汇总（``summary`` 仍是裸收益），供文本分组行
    下面补一行；``index`` 模式下这个键不出现，键序与旧版逐字节一致。
    """
    items = list(records)
    buckets: list[dict] = []
    scored: dict[str, dict | None] = {}
    for name in SOURCE_ORDER:
        subset = [record for record in items if record.get("source") == name]
        if not subset:
            continue
        sections: list[dict] = []
        for horizon in horizons:
            horizon_items = [
                item for item in items_by_horizon[horizon]
                if item.get("source") == name
            ]
            section = {
                "horizon": horizon,
                "observations": len(horizon_items),
                "summary": summarise(
                    item["ret"] for item in horizon_items
                ),
                "tiers": tier_rows(horizon_items),
                "excess": {
                    "available": benchmark_available,
                    "rows": excess_rows(horizon_items),
                },
            }
            if dual:
                attach_index_excess(section, horizon_items)
            attach_pool_excess(section, horizon_items, pool)
            sections.append(section)
        buckets.append(
            {"source": name, "n": len(subset), "horizons": sections}
        )
        scored[name] = score_summary(subset)

    has_scores = any(stats is not None for stats in scored.values())
    if has_scores:
        for bucket in buckets:
            bucket["score"] = scored[bucket["source"]]
            bucket["small_sample"] = is_small_sample(bucket)

    present = {record.get("source") for record in items}
    inferred = any(name in SOURCE_INFERRED_GROUPS for name in present)
    report = {
        "buckets": buckets,
        "inferred": inferred,
        "note": SOURCE_NOTE,
    }
    if has_scores:
        report["small_sample_min"] = SMALL_SAMPLE_MIN
    return report


def raw_action_report(
    records,
    items_by_horizon: dict[int, list[dict]],
    horizons,
    pool: bool = False,
    dual: bool = False,
) -> dict:
    """``--by-raw-action`` 的报告块：每组每 horizon 的观测数 / 汇总。

    ``records`` 必须是 ``analyse`` 里已经打好 ``raw_action`` 标记的记录
    （``items_by_horizon`` 的观测继承了同一个键）。``n`` 是归到该组的**信号
    行数**（不看 K 线），各组之和等于 ``rows``。``inferred`` 表示至少有一行
    是推断出来的（不是「整表都推断」：历史行和新行列值可以同表共存）。

    分数分布与 ``small_sample`` 只在**至少一组有有效分数**时才追加，门控与
    ``source_report`` 完全一致：缺 ``candidate_score`` 列时 ``score`` /
    ``small_sample`` / ``small_sample_min`` 三个键都不出现。

    ``pool`` 为真时每个 section 末尾多一个 ``pool_excess``（组内全部动作的池内
    超额汇总），``index`` 模式下不出现。
    """
    items = list(records)
    buckets: list[dict] = []
    scored: dict[str, dict | None] = {}
    for name in RAW_ACTION_ORDER:
        subset = [record for record in items if record.get("raw_action") == name]
        if not subset:
            continue
        sections: list[dict] = []
        for horizon in horizons:
            horizon_items = [
                item for item in items_by_horizon[horizon]
                if item.get("raw_action") == name
            ]
            section = {
                "horizon": horizon,
                "observations": len(horizon_items),
                "summary": summarise(
                    item["ret"] for item in horizon_items
                ),
            }
            if dual:
                attach_index_excess(section, horizon_items)
            attach_pool_excess(section, horizon_items, pool)
            sections.append(section)
        buckets.append(
            {"raw_action": name, "n": len(subset), "horizons": sections}
        )
        scored[name] = score_summary(subset)

    has_scores = any(stats is not None for stats in scored.values())
    if has_scores:
        for bucket in buckets:
            bucket["score"] = scored[bucket["raw_action"]]
            bucket["small_sample"] = is_small_sample(bucket)

    present = {record.get("raw_action") for record in items}
    inferred = any(
        isinstance(name, str) and name.endswith(RAW_ACTION_INFERRED_SUFFIX)
        for name in present
    )
    report = {
        "buckets": buckets,
        "inferred": inferred,
        "note": RAW_ACTION_NOTE,
    }
    if has_scores:
        report["small_sample_min"] = SMALL_SAMPLE_MIN
    return report


def regime_report(
    records,
    items_by_horizon: dict[int, list[dict]],
    horizons,
    pool: bool = False,
    dual: bool = False,
) -> dict:
    """``--by-regime`` 的报告块：每组每 horizon 的观测数 / 汇总。

    ``records`` 必须是 ``analyse`` 里已经打好 ``regime`` 标记的记录
    （``items_by_horizon`` 的观测继承了同一个键）。``n`` 是归到该档位的**信号
    行数**（不看 K 线），各组之和等于 ``rows``；档位顺序固定为 进攻 → 中性 →
    防御 → unknown，空组不出现。

    分数分布与 ``small_sample`` 的门控与 ``source_report`` 完全一致：至少一组
    有有效分数时才追加 ``score`` / ``small_sample`` / ``small_sample_min``，
    整表没有分数（老库缺列）时三个键都不出现。

    ``pool`` 为真时每个 section 末尾多一个 ``pool_excess``（组内全部动作的池内
    超额汇总），``index`` 模式下不出现。
    """
    items = list(records)
    buckets: list[dict] = []
    scored: dict[str, dict | None] = {}
    for name in REGIME_ORDER:
        subset = [record for record in items if record.get("regime") == name]
        if not subset:
            continue
        sections: list[dict] = []
        for horizon in horizons:
            horizon_items = [
                item for item in items_by_horizon[horizon]
                if item.get("regime") == name
            ]
            section = {
                "horizon": horizon,
                "observations": len(horizon_items),
                "summary": summarise(
                    item["ret"] for item in horizon_items
                ),
            }
            if dual:
                attach_index_excess(section, horizon_items)
            attach_pool_excess(section, horizon_items, pool)
            sections.append(section)
        buckets.append(
            {"regime": name, "n": len(subset), "horizons": sections}
        )
        scored[name] = score_summary(subset)

    has_scores = any(stats is not None for stats in scored.values())
    if has_scores:
        for bucket in buckets:
            bucket["score"] = scored[bucket["regime"]]
            bucket["small_sample"] = is_small_sample(bucket)

    report = {"buckets": buckets, "note": REGIME_NOTE}
    if has_scores:
        report["small_sample_min"] = SMALL_SAMPLE_MIN
    return report


def risk_report(
    records,
    items_by_horizon: dict[int, list[dict]],
    horizons,
    pool: bool = False,
    dual: bool = False,
) -> dict:
    """``--by-risk`` 的报告块：每组的行数 / 各 horizon 观测 / 动作分布。

    ``records`` 必须是 ``analyse`` 里已经打好 ``risk`` 标记的记录
    （``items_by_horizon`` 的观测继承了同一个键）。``n`` 是归到该组的**信号
    行数**（不看 K 线），各组之和等于 ``rows``；``actions`` 固定按
    买入/持有/卖出 列出组内行数（含 0，JSON 消费方可以直接取值）。组顺序固定
    为 通过 → 被拦 → unknown，空组不出现；老库缺列时由调用方整块省略。

    ``pool`` 为真时每个 section 末尾多一个 ``pool_excess``（组内全部动作的池内
    超额汇总），``index`` 模式下不出现。
    """
    items = list(records)
    buckets: list[dict] = []
    for name, subset in risk_groups(items):
        sections: list[dict] = []
        for horizon in horizons:
            horizon_items = [
                item for item in items_by_horizon[horizon]
                if risk_of(item) == name
            ]
            section = {
                "horizon": horizon,
                "observations": len(horizon_items),
                "summary": summarise(
                    item["ret"] for item in horizon_items
                ),
            }
            if dual:
                attach_index_excess(section, horizon_items)
            attach_pool_excess(section, horizon_items, pool)
            sections.append(section)
        actions = {action: 0 for action in ACTION_ORDER}
        for record in subset:
            action = record.get("action")
            if action in actions:
                actions[action] += 1
        buckets.append(
            {
                "risk": name,
                "n": len(subset),
                "horizons": sections,
                "actions": actions,
            }
        )
    return {"buckets": buckets, "note": RISK_NOTE}


def type_report(
    records,
    items_by_horizon: dict[int, list[dict]],
    horizons,
    pool: bool = False,
    dual: bool = False,
) -> dict:
    """``--by-type`` 的报告块：每组的行数 / 各 horizon 观测 / 收益汇总。

    ``records`` 必须是 ``analyse`` 里已经打好 ``type`` 标记的记录
    （``items_by_horizon`` 的观测继承了同一个键）。``n`` 是归到该组的**信号
    行数**（不看 K 线），各组之和等于 ``rows``；``summary`` 是组内全部动作的
    有效观测汇总（文本那一段的均值 / 胜率就取它）。组顺序固定为
    ``etf_sector`` → ``etf_broad`` → ``etf_strategy`` → ``stock`` →
    ``unknown``，空组不出现；缺列 / 整列 NULL 时全部归 ``unknown``，不报错。

    ``pool`` 为真时每个 section 末尾多一个 ``pool_excess``（组内全部动作的池内
    超额汇总），``index`` 模式下不出现。
    """
    items = list(records)
    buckets: list[dict] = []
    for name, subset in type_groups(items):
        sections: list[dict] = []
        for horizon in horizons:
            horizon_items = [
                item for item in items_by_horizon[horizon]
                if type_of(item) == name
            ]
            section = {
                "horizon": horizon,
                "observations": len(horizon_items),
                "summary": summarise(
                    item["ret"] for item in horizon_items
                ),
            }
            if dual:
                attach_index_excess(section, horizon_items)
            attach_pool_excess(section, horizon_items, pool)
            sections.append(section)
        buckets.append(
            {"type": name, "n": len(subset), "horizons": sections}
        )
    return {"buckets": buckets, "note": TYPE_NOTE}


def _lot_affordable(price: float) -> bool:
    """一手（``COMPOSITION_LOT_SIZE`` 股）买不买得起单标预算（整数分判定）。"""
    cents = int(round(price * 100))
    if cents <= 0:
        return False
    return cents * COMPOSITION_LOT_SIZE <= COMPOSITION_BUDGET_CENTS


def composition_of(rows) -> dict:
    """一组信号行的「构成」：行数 / 一手可买比例 / 类型分布 / 分数均值。

    ``--by-context`` 的「两臂构成」段与 ``contexts.buckets[*].composition``
    都用这一个函数。行里一般已经有 ``analyse`` 打好的 ``price`` / ``type`` /
    ``score`` 标记；直接拿 ``load_signals`` 的原始行调用时，这里按
    ``candidate_price`` / ``candidate_type`` / ``candidate_score`` 现归一
    （与 ``context_groups`` 就地补标记同一套路），脏值不抛异常。口径：

    * ``rows``：组内可读的信号行数（不看 K 线；非 Mapping 的脏行跳过），与
      bucket 的 ``n`` 相同；
    * ``buyable_ratio``：**有价格**的行里一手（100 股）买得起的占比（%，一位
      小数，``COMPOSITION_RATIO_DIGITS``）。分母只算价格可用的行 —— 缺价格的
      行无从判断，算进分母只会把比例压低成假的失衡；一行价格都没有时记
      ``None``（JSON 里是 ``null``，文本印 ``可买 n/a``）。判定用整数分，见
      ``_lot_affordable``；
    * ``types``：五个类型键**总是**都在（顺序 = ``TYPE_ORDER``，含 0；文本那
      一段才省略 0 个的类型），各键之和等于 ``rows``；
    * ``score_mean``：组内 ``candidate_score`` 的均值（只认真实有限数值，缺 /
      字符串 / NaN 跳过），保留 ``COMPOSITION_SCORE_DIGITS`` 位小数；一条都
      没有时 ``None``。用 ``fmean``（不加偏样本修正），与 ``summarise`` 同口径。
    """
    items = [row for row in rows if isinstance(row, Mapping)]
    counts = {name: 0 for name in TYPE_ORDER}
    priced = 0
    affordable = 0
    scores: list[float] = []
    for row in items:
        if isinstance(row, dict) and "type" not in row:
            # 与 context_groups 一样就地补标记：原始行直接进来时也认类型。
            row["type"] = normalise_type(row.get("candidate_type"))
        counts[type_of(row)] += 1
        price = normalise_price(row.get("price"))
        if price is None:
            price = normalise_price(row.get("candidate_price"))
        if price is not None:
            priced += 1
            if _lot_affordable(price):
                affordable += 1
        score = normalise_score(row.get("score"))
        if score is None:
            score = normalise_score(row.get("candidate_score"))
        if score is not None:
            scores.append(score)
    ratio = None
    if priced:
        ratio = round(affordable / priced * 100.0, COMPOSITION_RATIO_DIGITS)
    return {
        "rows": len(items),
        "buyable_ratio": ratio,
        "types": counts,
        "score_mean": (
            round(fmean(scores), COMPOSITION_SCORE_DIGITS) if scores else None
        ),
    }


def context_report(
    records,
    items_by_horizon: dict[int, list[dict]],
    horizons,
    pool: bool = False,
    dual: bool = False,
) -> dict:
    """``--by-context`` 的报告块：每组的行数 / 各 horizon 观测 / 收益汇总。

    与 ``type_report`` 同构：``records`` 必须是 ``analyse`` 里已经打好
    ``context`` 标记的记录（``items_by_horizon`` 的观测继承了同一个键）。
    ``n`` 是归到该组的**信号行数**（不看 K 线），各组之和等于 ``rows``；
    ``summary`` 是组内全部动作的有效观测汇总（文本那一段的均值 / 胜率就取
    它）。组顺序固定为 给了 → 没给 → 未知，空组不出现；缺列 / 整列 NULL 时
    全部归「未知」，不报错（``contexts`` 块照常出现，与 ``types`` 一致）。

    与 ``type_report`` 一样**不带**分数分布表：分数分布已由 ``--by-source`` /
    ``--by-raw-action`` / ``--by-regime`` 承担，这里保持同构（keys 固定为
    ``buckets`` / ``note``，bucket 固定为 ``context`` / ``n`` / ``horizons``）。

    唯一额外的是「两臂构成」：给了 / 没给**都**至少 1 行时，这两个 bucket 各
    多一个 ``composition`` 键（``COMPOSITION_KEYS`` 顺序，见
    ``composition_of``），文本那一段也只在同一个条件下打印；只有一臂时两个
    出口都不出现它 —— 文本与 JSON 的判据必须一致，否则消费方会按错的假设
    解析。

    ``pool`` 为真时每个 section 末尾多一个 ``pool_excess``（组内全部动作的池内
    超额汇总），``index`` 模式下不出现。
    """
    items = list(records)
    groups = context_groups(items)
    two_arms = all(
        any(name == arm and subset for name, subset in groups)
        for arm in CONTEXT_COMPOSITION_ARMS
    )
    buckets: list[dict] = []
    for name, subset in groups:
        sections: list[dict] = []
        for horizon in horizons:
            horizon_items = [
                item for item in items_by_horizon[horizon]
                if context_of(item) == name
            ]
            section = {
                "horizon": horizon,
                "observations": len(horizon_items),
                "summary": summarise(
                    item["ret"] for item in horizon_items
                ),
            }
            if dual:
                attach_index_excess(section, horizon_items)
            attach_pool_excess(section, horizon_items, pool)
            sections.append(section)
        bucket = {"context": name, "n": len(subset), "horizons": sections}
        if two_arms and name in CONTEXT_COMPOSITION_ARMS:
            bucket["composition"] = composition_of(subset)
        buckets.append(bucket)
    return {"buckets": buckets, "note": CONTEXT_NOTE}


def _empty_payload(
    since: str | None,
    benchmark: str,
    *,
    error: str | None = None,
    by_kind: bool = False,
    stability: bool = False,
    by_source: bool = False,
    by_raw_action: bool = False,
    by_regime: bool = False,
    by_risk: bool = False,
    by_type: bool = False,
    by_context: bool = False,
    by_month: bool = False,
    action: str | None = None,
    bench: str = BENCH_INDEX,
    bench_bars: str = BENCH_BARS_FROZEN,
) -> dict:
    payload = {
        "mode": "real",
        "benchmark": benchmark,
        "benchmark_available": False,
        "since": since,
        "rows": 0,
        "days": 0,
        "first_day": None,
        "last_day": None,
        "horizons": [],
        "error": error,
    }
    if by_kind:
        payload["kinds"] = {
            "buckets": [
                {"kind": kind, "n": 0, "horizons": []}
                for kind in KIND_ORDER
            ],
            "note": KIND_NOTE,
        }
    if stability:
        payload["stability"] = stability_report([])
    if by_source:
        payload["sources"] = {
            "buckets": [],
            "inferred": False,
            "note": SOURCE_NOTE,
        }
    if by_raw_action:
        payload["raw_actions"] = {
            "buckets": [],
            "inferred": False,
            "note": RAW_ACTION_NOTE,
        }
    if by_regime:
        payload["regimes"] = {"buckets": [], "note": REGIME_NOTE}
    if action:
        payload[PAYLOAD_ACTION_KEY] = action
    # --by-risk 的 risks 在 action 之后；--by-type 的 types 再排在 risks 之后，
    # --by-context 的 contexts 排在最末（整个 payload 的最后一个分组键）。
    # --by-month 的 months 先放空列表，main() 会在 _note_failures 之后把它移到
    # 最末。全部默认关闭时键序与旧版完全一致。
    if by_risk:
        payload["risks"] = {"buckets": [], "note": RISK_NOTE}
    if by_type:
        payload["types"] = {"buckets": [], "note": TYPE_NOTE}
    if by_context:
        payload["contexts"] = {"buckets": [], "note": CONTEXT_NOTE}
    if by_month:
        payload[MONTHLY_PAYLOAD_KEY] = []
    if normalise_bench(bench) == BENCH_POOL:
        # 空 payload 也保持 pool 模式的键序：pool_unmatched → 两段原因 →
        # bench_bars → bench（bench 最后）。
        payload[PAYLOAD_POOL_UNMATCHED_KEY] = 0
        payload[PAYLOAD_POOL_OUT_OF_RANGE_KEY] = 0
        payload[PAYLOAD_POOL_NO_POOL_KEY] = 0
        payload[PAYLOAD_BENCH_BARS_KEY] = normalise_bench_bars(bench_bars)
        payload[PAYLOAD_BENCH_KEY] = BENCH_POOL
    return payload


def _note_failures(payload: dict, count: int | None) -> dict:
    """默认口径下把「已排除的分析失败行数」追加到 payload 最末尾。

    ``count`` 为 ``None``（``--include-failures``，没过滤）或 0（干净库，一行
    都没剔）时不落键：前者要求输出与改动前逐字节一致，后者没剔掉任何行、不该
    凭空多一个键。真剔掉行时它排在 ``contexts`` / ``action`` 之后；若同时开了
    ``--by-month``，``main`` 随后会把 ``months`` 移到它后面，让 ``months`` 仍是
    整个 payload 的最后一个键。
    """
    if count:
        payload[PAYLOAD_FAILURES_KEY] = count
    return payload


def _move_months_last(payload: dict) -> dict:
    """把 ``--by-month`` 的 ``months`` 移到 payload 最末；没有该键时不动。"""
    if MONTHLY_PAYLOAD_KEY in payload:
        payload[MONTHLY_PAYLOAD_KEY] = payload.pop(MONTHLY_PAYLOAD_KEY)
    return payload


def _move_bench_last(payload: dict) -> dict:
    """把 pool 模式追加的五个键按固定顺序移到 payload 最末。

    ``analyse`` 之后 ``main`` 还会追加 ``action`` / ``failures`` / ``months``，
    所以这里统一收口：``bench`` 永远是最后一个键，顺序固定为
    ``pool_unmatched`` → ``pool_out_of_range`` → ``pool_no_pool`` →
    ``bench_bars`` → ``bench``；``index`` 模式没有这些键，调用无副作用。
    """
    for key in (
        PAYLOAD_POOL_UNMATCHED_KEY,
        PAYLOAD_POOL_OUT_OF_RANGE_KEY,
        PAYLOAD_POOL_NO_POOL_KEY,
        PAYLOAD_BENCH_BARS_KEY,
        PAYLOAD_BENCH_KEY,
    ):
        if key in payload:
            payload[key] = payload.pop(key)
    return payload


def analyse(
    signals: Iterable[Mapping],
    series_for,
    *,
    horizons=DEFAULT_HORIZONS,
    benchmark: str = DEFAULT_BENCHMARK,
    bench: str = BENCH_INDEX,
    bench_bars: str = BENCH_BARS_FROZEN,
    dual_bench: bool = False,
    pool_means=None,
    pool_calendar=None,
    since: str | None = None,
    by_kind: bool = False,
    stability: bool = False,
    by_source: bool = False,
    by_raw_action: bool = False,
    by_regime: bool = False,
    by_risk: bool = False,
    by_type: bool = False,
    by_context: bool = False,
    by_month: bool = False,
) -> dict:
    """把 signals 行 + K 线取数器变成固定键序的报告 dict。

    ``series_for(code)`` 返回 ``(dates, closes)`` / ``{"dates","closes"}`` /
    带 ``.get("date")/.get("close")`` 的 DataFrame；异常或坏形状按「没有行情」
    处理。``benchmark`` 也从同一个取数器取，取不到就把超额标成不可用。

    ``by_kind`` / ``stability`` / ``by_source`` / ``by_raw_action`` /
    ``by_regime`` / ``by_risk`` / ``by_type`` / ``by_context`` / ``by_month``
    默认 ``False``：此时返回的键序与旧版**完全一致**。打开后按 ``kinds`` →
    ``stability`` → ``sources`` → ``raw_actions`` → ``regimes`` → ``risks`` →
    ``types`` → ``contexts`` 的顺序追加到末尾；``by_month`` 再追加 ``months``
    （每个 horizon 一个 ``{"horizon", "months", "note"}`` 块，``months`` 来自
    :func:`monthly_ic`）。``main`` 会把 ``months`` 移到 ``failures`` 之后，
    保证它永远是 payload 的最后一个键。
    ``bench`` 选超额基准：``index``（默认）= 沪深300 自身收益；``pool`` = 同日
    候选池等权收益，此时由 ``pool_means`` 传入已算好的 :func:`pool_returns`
    结果（``{day: {horizon: 均值}}``，百分数）；缺的 ``(day, horizon)`` 那条
    信号在该周期超额留空、并计入 ``pool_unmatched``（= ``pool_out_of_range``
    + ``pool_no_pool``：前者是窗口越过日历末日、后者是当天没有池子）。
    ``pool_calendar`` 是建池子用的交易日历（``PoolMeans.calendar`` 会自动带上；
    直接喂 dict 时缺省为空，未配平全部记 ``no_pool``）。``bench_bars`` 只写进
    ``bench_bars`` 键供文本注明取数集合，不改变取数本身。``index`` 模式返回值
    与改动前逐字节一致（不追加任何键）。
    ``risk`` 标记只在整批原始行里**至少有一行**带 ``passed_risk`` 键（即真实
    库里有这一列）时打；全都没有（老库缺列）时 ``risks`` 整块不出现，避免把
    「没读到」误报成 unknown。``type`` / ``context`` 标记则每行都打：
    ``candidate_type`` / ``market_context`` 缺列或整列 NULL 时分别全部归
    ``unknown`` / 「未知」（这是任务要求的口径，两块本身照常出现）。
    """
    parsed_horizons = parse_horizons(horizons)
    bench_mode = normalise_bench(bench)
    bars_mode = normalise_bench_bars(bench_bars)
    use_pool = bench_mode == BENCH_POOL
    # --dual-bench 只在 pool 模式下有意义；index 模式传了也当没传（不报错、
    # 不加键、不多行），这样 --bench index 的输出与旧版逐字节一致。
    dual = bool(dual_bench) and use_pool
    # pool_means 由调用方算好注入（测试直接喂）；形状不对就当成空池。
    pool = pool_means if isinstance(pool_means, Mapping) else {}
    # 拆「未到期 / 池子缺失」要用建池子时那份日历：PoolMeans 自带；测试直接
    # 喂 dict 时看 pool_calendar；都没有就判断不了窗口，全部记 no_pool。
    calendar = pool_calendar
    if calendar is None:
        calendar = getattr(pool_means, "calendar", None)

    records: list[dict] = []
    raw_rows: list[Mapping] = []
    for raw in signals or ():
        record = normalise_signal(raw)
        if record is not None:
            records.append(record)
            raw_rows.append(raw)

    if by_source:
        # 逐行判定（与 --by-raw-action 同口径）：这一行读不到可识别的
        # decision_source 就回退推断；列里有非空但认不出的值则记 unknown。
        # 新行写入列值不会把同表的历史 NULL 行钉成 unknown —— 历史行永远没有
        # 真实值，整表口径等于在字段开始写入那天一次性作废既往数据。
        for record, raw in zip(records, raw_rows):
            record["source"] = normalise_source(raw)
    # 分数既用于 --by-* 的分数分布，也是同日 IC 的第三个排序变量，所以不管
    # 开不开分组都打这一列；缺列 / 脏值记 None，只影响分数自己的统计。
    for record, raw in zip(records, raw_rows):
        record["score"] = normalise_score(raw.get("candidate_score"))
    if by_type:
        for record, raw in zip(records, raw_rows):
            record["type"] = normalise_type(raw.get("candidate_type"))
    if by_context:
        # 与 type 一样每行都打：老库缺 market_context 列时 get() 给 None，
        # 全部落「未知」，contexts 块照常出现。构成段还要行级的价格 / 类型 /
        # 分数，所以顺手一起打：`price` 归一成「正的有限浮点 or None」，
        # `type` 已经由 --by-type 打过时不覆盖（同一个 normalise_type，同口径），
        # 分数上面已无条件打过。
        for record, raw in zip(records, raw_rows):
            record["context"] = normalise_context(raw.get("market_context"))
            record["price"] = normalise_price(raw.get("candidate_price"))
            if "type" not in record:
                record["type"] = normalise_type(raw.get("candidate_type"))
    if by_raw_action:
        for record, raw in zip(records, raw_rows):
            record["raw_action"] = normalise_raw_action(raw)
    if by_regime:
        regime_of = make_regime_lookup()
        for record, raw in zip(records, raw_rows):
            record["regime"] = regime_of(regime_day(raw, record))
    risk_available = False
    if by_risk:
        # 只按「整批行里有没有这个键」判断列是否存在：loader 要么全 SELECT
        # 这一列，要么全不 SELECT；注入的测试数据逐行缺键时也由这里兜底。
        risk_available = any(
            isinstance(raw, Mapping) and "passed_risk" in raw
            for raw in raw_rows
        )
        if risk_available:
            for record, raw in zip(records, raw_rows):
                record["risk"] = normalise_risk(raw.get("passed_risk"))

    cache: dict[str, object] = {}

    def get_series(code: str):
        if code not in cache:
            cache[code] = _fetch_series(series_for, code)
        return cache[code]

    bench = get_series(benchmark) if (benchmark and records) else None
    # pool 模式的「可不可用」看池子本身有没有均值，而不是指数序列在不在。
    excess_available = bool(pool) if use_pool else bench is not None
    days = {record["day"] for record in records}
    sections: list[dict] = []
    items_by_horizon: dict[int, list[dict]] = {}
    for horizon in parsed_horizons:
        if use_pool:
            # 池子均值是逐日现成的，不需要指数序列；先按原口径算 ret，再换基准。
            # dual 模式同时要指数超额：observations 正常取指数基准（item["excess"]
            # = 个股 − 指数），池内值另存 item["pool_excess"]；非 dual 保持旧行为
            # （observations 不看指数，item["excess"] 直接写池内值）。
            items = observations(
                records, get_series, bench if dual else None, horizon
            )
            for item in items:
                mean = pool_mean(pool, item["day"], horizon)
                pool_value = (
                    _round(item["ret"] - mean, 6) if mean is not None else None
                )
                if dual:
                    item["pool_excess"] = pool_value
                else:
                    item["excess"] = pool_value
        else:
            items = observations(records, get_series, bench, horizon)
        items_by_horizon[horizon] = items
        sections.append(
            {
                "horizon": horizon,
                "observations": len(items),
                "tiers": tier_rows(items),
                "excess": {
                    "available": excess_available,
                    "rows": excess_rows(items),
                },
                "ic": cross_section_ic(items),
                "buckets": confidence_buckets(items),
            }
        )

    pool_unmatched = 0
    pool_out_of_range = 0
    pool_no_pool = 0
    if use_pool:
        # 按信号计，但口径是「**一个周期都配不上**」才算未配平。
        #
        # 曾经写成「任意一个周期配不上就算未配平」，结果真机打出「配平：14/49」——
        # 而 1 日的超额表明明有 23 条观测。差额来自 10 日周期：那些信号的池子
        # 好端端的，只是 10 个交易日还没到期。把「还没到期」说成「池子缺失」
        # 会让读者以为数据有问题，去看根本不存在的东西。
        #
        # 所以未配平再拆两段：窗口越过日历末日（未到期）与当天没有池子分开报，
        # 两段之和就是 pool_unmatched（每个信号只进一段）。
        pool_out_of_range, pool_no_pool = pool_unmatched_split(
            records,
            pool,
            parsed_horizons,
            calendar,
        )
        pool_unmatched = pool_out_of_range + pool_no_pool

    payload = {
        "mode": "real",
        "benchmark": benchmark,
        "benchmark_available": bench is not None,
        "since": since,
        "rows": len(records),
        "days": len(days),
        "first_day": min(days) if days else None,
        "last_day": max(days) if days else None,
        "horizons": sections,
        "error": None,
    }
    if by_kind:
        payload["kinds"] = kind_report(
            records,
            items_by_horizon,
            parsed_horizons,
            excess_available,
        )
    if stability:
        payload["stability"] = stability_report(records)
    if by_source:
        payload["sources"] = source_report(
            records,
            items_by_horizon,
            parsed_horizons,
            excess_available,
            pool=use_pool,
            dual=dual,
        )
    if by_raw_action:
        payload["raw_actions"] = raw_action_report(
            records,
            items_by_horizon,
            parsed_horizons,
            pool=use_pool,
            dual=dual,
        )
    if by_regime:
        payload["regimes"] = regime_report(
            records,
            items_by_horizon,
            parsed_horizons,
            pool=use_pool,
            dual=dual,
        )
    if risk_available:
        payload["risks"] = risk_report(
            records,
            items_by_horizon,
            parsed_horizons,
            pool=use_pool,
            dual=dual,
        )
    if by_type:
        payload["types"] = type_report(
            records,
            items_by_horizon,
            parsed_horizons,
            pool=use_pool,
            dual=dual,
        )
    if by_context:
        # contexts 永远排在 types 之后，是整个 payload 的最后一个分组键。
        payload["contexts"] = context_report(
            records,
            items_by_horizon,
            parsed_horizons,
            pool=use_pool,
            dual=dual,
        )
    if by_month:
        payload[MONTHLY_PAYLOAD_KEY] = [
            {"horizon": horizon, **monthly_ic(items_by_horizon[horizon])}
            for horizon in parsed_horizons
        ]
    if use_pool:
        # 只追加到最末：pool_unmatched → 两段原因 → bench_bars → bench
        # （bench 永远是最后一个键）。
        payload[PAYLOAD_POOL_UNMATCHED_KEY] = pool_unmatched
        payload[PAYLOAD_POOL_OUT_OF_RANGE_KEY] = pool_out_of_range
        payload[PAYLOAD_POOL_NO_POOL_KEY] = pool_no_pool
        payload[PAYLOAD_BENCH_BARS_KEY] = bars_mode
        payload[PAYLOAD_BENCH_KEY] = bench_mode
    return payload


# ---------------------------------------------------------------------------
# 真实数据源（只读；测试用注入替身，不碰 Mongo / 真库）
# ---------------------------------------------------------------------------

def load_signals(since: str | None = None, db_path=None) -> list[dict]:
    """只读读取 ``signals`` 表的 real 分析记录。

    不用 ``storage.get_conn()``：它会在首次连接时建表/补列（写操作），而这里
    只需要读。用 SQLite URI 的 ``mode=ro`` + ``PRAGMA query_only=ON`` 双保险。

    ``analysis_kind`` / ``decision_source`` / ``raw_action`` / ``reasoning`` /
    ``candidate_score`` / ``candidate_type`` / ``candidate_price`` /
    ``passed_risk`` / ``reject_reason`` / ``market_context`` 十列都可能还不存在
    （``raw_action`` 是后补的模型原判列，历史库也没有 reasoning，
    ``candidate_score`` / ``candidate_type`` / ``candidate_price`` 是后补的候选
    列，``passed_risk`` / ``reject_reason`` 是风控列，``market_context`` 是
    后补的「这次分析有没有把大盘档位交给模型」三态列），所以先看
    ``PRAGMA table_info``：有就一起 SELECT，没有就少读一列 —— 缺列时历史行
    逐行回退推断（来源 / 原判）/ 分数记缺 / 类型记 ``unknown`` / 价格记缺
    （构成段写「可买 n/a」）/ 行里没有风控键 / 上下文记「未知」，脚本照常
    可用（老库上 ``--by-context`` 不报错，全部落「未知」）。
    """
    from backend import storage

    path = Path(db_path) if db_path is not None else Path(storage.DB_PATH)
    if not path.exists():
        raise SignalDataError(f"信号库不存在：{path}")
    uri = path.resolve().as_uri() + "?mode=ro"
    try:
        conn = sqlite3.connect(uri, uri=True)
    except sqlite3.Error as exc:
        raise SignalDataError(f"无法只读打开信号库 {path}：{exc}") from exc
    try:
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA query_only=ON")
        columns = {
            row[1] for row in conn.execute("PRAGMA table_info(signals)")
        }
        selected = "stock_code, action, confidence, created_at"
        for optional in (
            "analysis_kind",
            "decision_source",
            "raw_action",
            "reasoning",
            "candidate_score",
            "candidate_type",
            "candidate_price",
            "passed_risk",
            "reject_reason",
            "market_context",
        ):
            if optional in columns:
                selected += f", {optional}"
        sql = (
            f"SELECT {selected} FROM signals "
            "WHERE mode='real' AND action IN ('买入', '持有', '卖出')"
        )
        params: list[str] = []
        if since:
            sql += " AND created_at >= ?"
            params.append(since)
        sql += " ORDER BY created_at, id"
        return [dict(row) for row in conn.execute(sql, params)]
    except sqlite3.Error as exc:
        raise SignalDataError(f"读取 signals 失败：{exc}") from exc
    finally:
        conn.close()


def make_series_for(collection: str | None = None):
    """返回带缓存的 ``bar_store.load_bars`` 取数器（异常降级成无行情）。

    默认读 ``daily_bars_frozen``：42.2 的 A/B/C/D 就是这份冻结快照。线上
    ``daily_bars`` 在 42.2 之后补过数据，直接读它会得到另一组 n。需要对照
    活库时传 ``collection="daily_bars"`` 或设 ``QUANT_BARS_COLLECTION``。

    ``bar_store.load_bars`` 只认模块级 ``COLL``，这里在单次取数前后临时
    切换并恢复；CLI 是单线程，不会和别的取数并发。
    """
    target = (
        collection
        or os.getenv("QUANT_BARS_COLLECTION")
        or DEFAULT_BARS_COLLECTION
    ).strip()
    cache: dict[str, object] = {}

    def series_for(code: str):
        key = str(code).strip()
        if key not in cache:
            original = bar_store.COLL
            try:
                if original != target:
                    bar_store.COLL = target
                cache[key] = bar_store.load_bars(key)
            except Exception:  # noqa: BLE001 - 单只票读挂了不该拖垮整批
                cache[key] = None
            finally:
                if bar_store.COLL != original:
                    bar_store.COLL = original
        return cache[key]

    return series_for


def _pool_series(series_for):
    """给 ``pool_returns`` 用的 ``code -> {日期: 收盘}`` 取数器（带缓存）。"""
    cache: dict[str, dict | None] = {}

    def closes(code):
        key = str(code).strip()
        if key not in cache:
            try:
                cache[key] = _closes_by_day(series_for(key))
            except Exception:  # noqa: BLE001 - 单只票读挂了只影响这一只
                cache[key] = None
        return cache[key]

    return closes


def pool_means_for(
    series_for,
    signals,
    horizons,
    *,
    since=None,
    collection=None,
) -> PoolMeans:
    """pool 模式的池子均值（真实数据源：Mongo 筛选文档 + K 线）。

    日历用 ``IDX000300`` 的日期序列（与 ``--bench index`` 同一种取数，但
    ``series_for`` 可能绑在 ``--bench-bars`` 选的集合上），文档窗口按信号日的
    最小 / 最大取。``load_documents`` 惰性 import，避免 ``recommendation_review``
    与本模块的环依赖。任何一步取数失败（Mongo 不可用、指数没 K 线、文档读挂）
    都降级成空池（:class:`PoolMeans`，空 dict）：分析器只读，不能因为基准取
    不到就崩。

    ``collection`` 只用于文本注明取数集合；日历与末日跟着返回值一起带出，
    供 ``analyse`` 拆分「未到期 / 池子缺失」。
    """
    try:
        index = _fetch_series(series_for, DEFAULT_BENCHMARK)
        if index is None:
            return PoolMeans(collection=collection)
        calendar = [_iso_day(day) for day in index[0]]
        records = [
            record
            for record in map(normalise_signal, signals or ())
            if record is not None
        ]
        days = sorted({record["day"] for record in records})
        from backend.scripts.recommendation_review import load_documents

        documents = load_documents(
            start=days[0] if days else since,
            end=days[-1] if days else None,
        )
        return PoolMeans(
            pool_returns(documents, _pool_series(series_for), calendar, horizons),
            collection=collection,
            calendar=calendar,
        )
    except Exception:  # noqa: BLE001 - 池子取不到就留空，由文本 / JSON 提示
        return PoolMeans(collection=collection)


# ---------------------------------------------------------------------------
# 文本报告（行宽 <= LINE_WIDTH 显示列；中文按 2 列）
# ---------------------------------------------------------------------------

def _signed(value, digits: int = 2) -> str:
    if value is None:
        return "n/a"
    return f"{value:+.{digits}f}"


def _rate(value) -> str:
    if value is None:
        return "n/a"
    return f"{value:.1f}%"


def _signed_percent(value) -> str:
    """带百分号的均值：``+1.02%`` / ``-1.00%``；没有值 ``n/a``（不拖 ``%``）。"""
    if value is None:
        return "n/a"
    return f"{value:+.2f}%"


def _table(headers, widths, rows, aligns=None) -> list[str]:
    if aligns is None:
        aligns = ["left"] + ["right"] * (len(widths) - 1)
    lines = [
        "  ".join(
            _pad_cell(text, width, align)
            for text, width, align in zip(headers, widths, aligns)
        ),
        "-" * (sum(widths) + 2 * (len(widths) - 1)),
    ]
    for row in rows:
        lines.append(
            "  ".join(
                _pad_cell(str(cell), width, align)
                for cell, width, align in zip(row, widths, aligns)
            )
        )
    return lines


def _tier_table(rows: list[dict]) -> list[str]:
    body = [
        [
            row["action"],
            str(row["n"]),
            _signed(row["mean"]),
            _signed(row["median"]),
            _rate(row["win_rate"]),
        ]
        for row in rows
    ]
    return _table(["动作", "n", "均值", "中位", "胜率"], [6, 6, 9, 9, 8], body)


def _ic_table(section: dict) -> list[str]:
    empty = {"n": 0, "mean": None, "median": None, "positive": 0}
    body = []
    for label, key in (
        ("置信度", "confidence"),
        ("动作", "action"),
        ("分数", IC_SCORE_KEY),
    ):
        # 三个变量全空时 JSON 里没有 score 键（保持旧结构），文本仍要有
        # 「分数」这一行——所以这里用 get 兜底成空指标。
        metric = section.get(key) or empty
        positive = (
            f"{metric['positive']}/{metric['n']}" if metric["n"] else "-"
        )
        body.append(
            [
                label,
                str(section["sections"]),
                str(metric["n"]),
                _signed(metric["mean"], 3),
                _signed(metric["median"], 3),
                positive,
            ]
        )
    return _table(
        ["指标", "截面≥5", "有效天", "均值", "中位", "正/总"],
        [10, 8, 8, 9, 9, 9],
        body,
    )


def _month_lines(entry: Mapping) -> list[str]:
    """一个月一行：``2026-06  截面 5  分数 -0.312（有效 4 天） ...``。"""
    month = str(entry.get("month") or MONTHLY_UNKNOWN)
    sections = entry.get("sections")
    sections = sections if isinstance(sections, int) else 0
    metrics = entry.get("metrics")
    metrics = metrics if isinstance(metrics, Mapping) else {}

    parts = [month, f"截面 {sections}"]
    compact_parts = [month, f"截面{sections}"]
    for key, metric in metrics.items():
        label = MONTHLY_METRIC_LABELS.get(key, str(key))
        if not isinstance(metric, Mapping):
            metric = {}
        mean = metric.get("mean")
        n = metric.get("n")
        n = n if isinstance(n, int) else 0
        parts.append(f"{label} {_signed(mean, 3)}（有效 {n} 天）")
        compact_parts.append(f"{label}{_signed(mean, 3)}/{n}")

    line = "  ".join(parts)
    if _display_width(line) > LINE_WIDTH:
        # 月份行极端情况下（截面/有效天数很多）会超宽：去掉空格和「有效天」
        # 说明，保留全部数字；仍然超宽就交给 _clip 截断。
        line = " ".join(compact_parts)
    return [_clip(line, LINE_WIDTH)]


def _month_block(blocks: Iterable[Mapping]) -> list[str]:
    """渲染 ``--by-month`` 的月块；每个 horizon 一个块，块间空一行。"""
    lines: list[str] = []
    for block in blocks or ():
        if not isinstance(block, Mapping):
            continue
        lines.append("")
        lines.append(MONTHLY_TITLE)
        months = block.get("months") or []
        if not months:
            lines.append(MONTHLY_EMPTY_TEXT)
            continue
        for entry in months:
            if isinstance(entry, Mapping):
                lines.extend(_month_lines(entry))
    return lines


def _bucket_table(rows: list[dict]) -> list[str]:
    body = [
        [
            row["bucket"],
            str(row["n"]),
            _signed(row["mean"]),
            _signed(row["median"]),
            _rate(row["win_rate"]),
        ]
        for row in rows
    ]
    return _table(["区间", "n", "均值", "中位", "胜率"], [12, 6, 9, 9, 8], body)


def _plain(value, digits: int = 2) -> str:
    if value is None:
        return "n/a"
    return f"{value:.{digits}f}"


def _kind_block(payload: dict) -> list[str]:
    """``--by-kind`` 文本块：固定三桶 + 每 horizon 一张 kind×动作表。"""
    block = payload["kinds"]
    buckets = block["buckets"]
    lines = ["", "按 analysis_kind 分组（deep / fast / unknown）", block["note"]]
    counts = "  ".join(f"{bucket['kind']}={bucket['n']}" for bucket in buckets)
    lines.append(
        f"分组行数：{counts}（合计 {sum(bucket['n'] for bucket in buckets)}）"
    )
    if not buckets or not buckets[0]["horizons"]:
        return lines

    for index, first in enumerate(buckets[0]["horizons"]):
        horizon = first["horizon"]
        lines.append("")
        lines.append(f"horizon {horizon} 交易日 · 按 analysis_kind")
        body = []
        for bucket in buckets:
            section = bucket["horizons"][index]
            tiers = {row["action"]: row for row in section["tiers"]}
            excess = {row["action"]: row for row in section["excess"]["rows"]}
            for action in ACTION_ORDER:
                tier = tiers[action]
                extra = excess[action]
                body.append(
                    [
                        bucket["kind"],
                        action,
                        str(tier["n"]),
                        _signed(tier["mean"]),
                        _signed(tier["median"]),
                        _rate(tier["win_rate"]),
                        str(extra["n"]),
                        _signed(extra["mean"]),
                    ]
                )
        lines.extend(
            _table(
                ["kind", "动作", "n", "均值", "中位", "胜率", "超额n", "超额均值"],
                [8, 6, 6, 9, 9, 8, 7, 9],
                body,
                ["left", "left", "right", "right", "right", "right", "right", "right"],
            )
        )
    return lines


def _stability_cells(stats: dict) -> list[str]:
    return [
        str(stats["sequences"]),
        str(stats["signals"]),
        str(stats["flips"]),
        str(stats["runs"]),
        _plain(stats["mean_run"]),
    ]


def _stability_block(payload: dict) -> list[str]:
    """``--stability`` 文本块：全样本一行，随后只列出现过的 kind。"""
    block = payload["stability"]
    body = [["全样本"] + _stability_cells(block["overall"])]
    for row in block["by_kind"]:
        body.append([row["kind"]] + _stability_cells(row))
    return [
        "",
        "动作稳定性（同一 code 按日排序）",
        "flips=相邻动作变化次数  runs=连续同向段数  mean_run=信号总数/总段数",
        *_table(
            ["样本", "序列", "信号", "flips", "runs", "平均段长"],
            [10, 6, 6, 7, 6, 9],
            body,
        ),
    ]


def _pool_excess_line(
    payload: dict, section: dict, *, horizon: int | None = None
) -> list[str]:
    """``--bench pool`` 分组行的池内超额补充行（缩进两格，行宽 <= ``LINE_WIDTH``）。

    只有 pool 模式才返回内容：``index``（默认）下返回空列表，六个分组块的文本
    与旧版逐字节一致。``horizon`` 只在把多个周期拼成一行的块里传
    （``--by-risk`` / ``--by-type`` / ``--by-context``）—— 那些块的一行里有多个
    周期，补充行必须自带 ``N 日`` 才知道说的是哪一行；逐周期一行的块
    （``--by-source`` / ``--by-raw-action`` / ``--by-regime``）传 ``None``，补充
    行紧跟在对应分组行之后。

    组内一条超额观测都没有（池子缺失或不足 ``MIN_POOL_SIZE`` 只）时打
    ``池内超额 n/a``：宁可说没有，也不拿 0 冒充。
    """
    if payload.get(PAYLOAD_BENCH_KEY) != BENCH_POOL:
        return []
    label = POOL_EXCESS_LABEL
    if horizon is not None:
        label = f"{label} {horizon} 日"
    stats = section.get(POOL_EXCESS_KEY)
    if not isinstance(stats, Mapping) or not stats.get("n"):
        return [POOL_EXCESS_EMPTY_LINE.format(label)]
    return [
        POOL_EXCESS_FULL_LINE.format(
            label,
            _signed_percent(stats["mean"]),
            _signed(stats["median"]),
            _rate(stats["win_rate"]),
            stats["n"],
        )
    ]


def _index_excess_line(
    payload: dict, section: dict, *, horizon: int | None = None
) -> list[str]:
    """``--dual-bench`` 分组行的指数超额补充行，紧挨在池内超额行前面。

    由六个分组块的渲染路径按 ``dual`` 标志决定是否调用（``index`` 模式即使
    传了 ``--dual-bench`` 也走不到这里），这里再守一道 ``payload`` 的 bench
    判断，误调也不会多印。数据源是 ``section["index_excess"]``（= 个股收益 −
    沪深300 同期收益，pp，与池内超额同口径）；``horizon`` 的用法与
    :func:`_pool_excess_line` 完全相同：拼行块传周期，逐周期一行的块传
    ``None``。组内没有一条有效指数超额时印 ``指数超额 n/a``。
    """
    if payload.get(PAYLOAD_BENCH_KEY) != BENCH_POOL:
        return []
    label = DUAL_BENCH_LABEL
    if horizon is not None:
        label = f"{label} {horizon} 日"
    stats = section.get(INDEX_EXCESS_KEY)
    if not isinstance(stats, Mapping) or not stats.get("n"):
        return [INDEX_EXCESS_EMPTY_LINE.format(label)]
    return [
        INDEX_EXCESS_FULL_LINE.format(
            label,
            _signed_percent(stats["mean"]),
            _signed(stats["median"]),
            _rate(stats["win_rate"]),
            stats["n"],
        )
    ]


def _packed_pool_excess_lines(
    payload: dict, sections: list[dict], *, dual: bool = False
) -> list[str]:
    """拼行块（``--by-risk`` / ``--by-type`` / ``--by-context``）的补充行。

    这三个块把多个周期拼在一条分组行里，所以补充行要逐个周期印、并带
    ``N 日`` 前缀，读者才知道说的是哪个周期。逐周期一行的块不用这个 helper
    （直接 ``_pool_excess_line(payload, section)`` 即可）。``index`` 模式下每
    个周期都返回空列表，文本与旧版逐字节一致。

    ``dual`` 打开时每个周期先印指数超额、紧接着印池内超额 —— 同一个
    ``N 日`` 的两行必须相邻，读者才能直接相减看池子 beta。
    """
    lines: list[str] = []
    for section in sections:
        horizon = section["horizon"]
        if dual:
            lines.extend(_index_excess_line(payload, section, horizon=horizon))
        lines.extend(_pool_excess_line(payload, section, horizon=horizon))
    return lines


def _source_block(payload: dict, *, dual: bool = False) -> list[str]:
    """``--by-source`` 文本块：每组每 horizon 一行
    ``组名  N 条 h 日 +x.xx% 胜率 y%``；组末再一行
    ``分数 均值 … 中位 …（n=…，缺 …）``（整份报告没读到分数时省略）。
    """
    block = payload["sources"]
    buckets = block["buckets"]
    lines = [
        "",
        "按结论来源分组（decision_source；缺列/NULL/空串时按 reasoning 推断）",
        block["note"],
    ]
    counts = "  ".join(
        f"{bucket['source']}={bucket['n']}" for bucket in buckets
    )
    lines.append(
        f"来源行数：{counts or '无'}（合计 {sum(bucket['n'] for bucket in buckets)}）"
    )
    for bucket in buckets:
        for section in bucket["horizons"]:
            summary = section["summary"]
            # 「观测 N 条」是该周期**到期可算**的观测数，「组内 M 行」是归到该组的
            # 信号行数 —— 两者不等（近几天的信号还没到期），只印前者会让读者以为
            # 分组数错了（来源行数 2，明细 0 条）。
            lines.append(
                "{}  观测 {} 条（组内 {} 行）  {} 日 {} 胜率 {}".format(
                    bucket["source"],
                    section["observations"],
                    bucket["n"],
                    section["horizon"],
                    _signed_percent(summary["mean"]),
                    _rate(summary["win_rate"]),
                )
            )
            if dual:
                lines.extend(_index_excess_line(payload, section))
            lines.extend(_pool_excess_line(payload, section))
        # 分数分布按组只印一行，放在该组所有周期行之后。没有 score 键说明这
        # 份报告根本没读到分数列，整段不出现（老库输出逐字节不变）。
        if "score" not in bucket:
            continue
        score = bucket["score"]
        if score is None:
            lines.append(SOURCE_SCORE_EMPTY)
            if bucket["small_sample"]:
                lines.append(f"{bucket['source']}  {SOURCE_SMALL_TEXT}")
            continue
        score_line = "分数 均值 {} 中位 {}（n={}，缺 {}）".format(
            _plain(score["mean"], SOURCE_SCORE_DIGITS),
            _plain(score["median"], SOURCE_SCORE_DIGITS),
            score["n"],
            score["missing"],
        )
        if bucket["small_sample"]:
            score_line += SOURCE_SMALL_MARK
        lines.append(score_line)
    return lines


def _counts_line(prefix: str, parts: list[str], suffix: str) -> list[str]:
    """把 ``prefix + parts + suffix`` 折成不超过 ``LINE_WIDTH`` 显示列的行。

    分组最多 8 个（买入/持有/卖出/unknown 的列口径与推断口径），一行放不下，
    直接 ``_clip`` 会把「（合计 N）」截掉。这里按段折行，续行缩进到 ``prefix``
    之后的列，信息不丢；一段都放不下时独占一行（单段最长约 20 列，不会溢出）。
    """
    if not parts:
        return [prefix + suffix]
    lines: list[str] = []
    indent = " " * _display_width(prefix)
    current = prefix
    first = True
    for index, part in enumerate(parts):
        joiner = "" if first else "  "
        is_last = index == len(parts) - 1
        tail = suffix if is_last else ""
        if _display_width(current + joiner + part + tail) <= LINE_WIDTH:
            current += joiner + part
        else:
            lines.append(current)
            current = indent + part
        first = False
    lines.append(current + suffix)
    return lines


def _raw_action_block(payload: dict, *, dual: bool = False) -> list[str]:
    """``--by-raw-action`` 文本块：每组每 horizon 一行
    ``组名  N 条（组内 M 行）  h 日 +x.xx% 胜率 y%``；组末再一行分数分布
    （整份报告没读到分数时省略）。格式与 ``_source_block`` 保持一致。
    """
    block = payload["raw_actions"]
    buckets = block["buckets"]
    lines = [
        "",
        "按模型原始判断分组（raw_action；缺列/NULL 时按 reasoning 推断）",
        block["note"],
    ]
    counts = [f"{bucket['raw_action']}={bucket['n']}" for bucket in buckets]
    lines.extend(
        _counts_line(
            "模型原判行数：",
            counts or ["无"],
            "（合计 {}）".format(sum(bucket["n"] for bucket in buckets)),
        )
    )
    for bucket in buckets:
        for section in bucket["horizons"]:
            summary = section["summary"]
            lines.append(
                "{}  观测 {} 条（组内 {} 行）  {} 日 {} 胜率 {}".format(
                    bucket["raw_action"],
                    section["observations"],
                    bucket["n"],
                    section["horizon"],
                    _signed_percent(summary["mean"]),
                    _rate(summary["win_rate"]),
                )
            )
            if dual:
                lines.extend(_index_excess_line(payload, section))
            lines.extend(_pool_excess_line(payload, section))
        # 分数分布按组只印一行，门控与 _source_block 相同：没有 score 键说明
        # 整份报告没读到分数列，整段不出现（老库输出逐字节不变）。
        if "score" not in bucket:
            continue
        score = bucket["score"]
        if score is None:
            lines.append(RAW_ACTION_SCORE_EMPTY)
            if bucket["small_sample"]:
                lines.append(
                    f"{bucket['raw_action']}  {RAW_ACTION_SMALL_TEXT}"
                )
            continue
        score_line = "分数 均值 {} 中位 {}（n={}，缺 {}）".format(
            _plain(score["mean"], SOURCE_SCORE_DIGITS),
            _plain(score["median"], SOURCE_SCORE_DIGITS),
            score["n"],
            score["missing"],
        )
        if bucket["small_sample"]:
            score_line += RAW_ACTION_SMALL_MARK
        lines.append(score_line)
    return lines


def _regime_block(payload: dict, *, dual: bool = False) -> list[str]:
    """``--by-regime`` 文本块：每档每 horizon 一行
    ``档位  N 条（组内 M 行）  h 日 +x.xx% 胜率 y%``；组末再一行分数分布
    （整份报告没读到分数时省略）。行格式与 ``_source_block`` 一致；标题行
    已经写明「取不到的归 unknown」，所以这里不再单独印 note。
    """
    block = payload["regimes"]
    buckets = block["buckets"]
    lines = ["", REGIME_TITLE]
    counts = [f"{bucket['regime']}={bucket['n']}" for bucket in buckets]
    lines.extend(
        _counts_line(
            REGIME_COUNTS_PREFIX,
            counts or ["无"],
            "（合计 {}）".format(sum(bucket["n"] for bucket in buckets)),
        )
    )
    for bucket in buckets:
        for section in bucket["horizons"]:
            summary = section["summary"]
            lines.append(
                "{}  观测 {} 条（组内 {} 行）  {} 日 {} 胜率 {}".format(
                    bucket["regime"],
                    section["observations"],
                    bucket["n"],
                    section["horizon"],
                    _signed_percent(summary["mean"]),
                    _rate(summary["win_rate"]),
                )
            )
            if dual:
                lines.extend(_index_excess_line(payload, section))
            lines.extend(_pool_excess_line(payload, section))
        # 分数分布按组只印一行，门控与 _source_block 相同：没有 score 键说明
        # 整份报告没读到分数列，整段不出现（老库输出逐字节不变）。
        if "score" not in bucket:
            continue
        score = bucket["score"]
        if score is None:
            lines.append(REGIME_SCORE_EMPTY)
            if bucket["small_sample"]:
                lines.append(f"{bucket['regime']}  {REGIME_SMALL_TEXT}")
            continue
        score_line = "分数 均值 {} 中位 {}（n={}，缺 {}）".format(
            _plain(score["mean"], SOURCE_SCORE_DIGITS),
            _plain(score["median"], SOURCE_SCORE_DIGITS),
            score["n"],
            score["missing"],
        )
        if bucket["small_sample"]:
            score_line += REGIME_SMALL_MARK
        lines.append(score_line)
    return lines


def _risk_block(payload: dict, *, dual: bool = False) -> list[str]:
    """``--by-risk`` 文本块：固定三组计数 + 每组各周期收益 + 动作分布。

    组行把 ``--horizons`` 的所有周期拼在一行（``1 日 … 5 日 …``），超宽由
    ``_counts_line`` 折行；「观测 N 条」取第一个周期的有效观测数（与
    ``_source_block`` 同义：该周期到期可算的条数），「组内 M 行」是该组的信号
    行数。动作分布只列非零项，全零写「无」。空组不出现；标题已写明
    NULL/缺列归 unknown，所以不再单独印 note。
    """
    block = payload["risks"]
    buckets = block["buckets"]
    counts = {bucket["risk"]: bucket["n"] for bucket in buckets}
    lines = ["", RISK_TITLE]
    parts = [f"{name}={counts.get(name, 0)}" for name in RISK_ORDER]
    lines.extend(
        _counts_line(
            RISK_COUNTS_PREFIX,
            parts,
            "（合计 {}）".format(sum(counts.values())),
        )
    )
    for bucket in buckets:
        sections = bucket["horizons"]
        first = sections[0] if sections else None
        prefix = "{}  观测 {} 条（组内 {} 行）  ".format(
            bucket["risk"],
            first["observations"] if first is not None else 0,
            bucket["n"],
        )
        segments: list[str] = []
        for section in sections:
            summary = section["summary"]
            if section["observations"] <= 0:
                segments.append(f"{section['horizon']} 日 无观测")
                continue
            segments.append(
                "{} 日 均值 {} 胜率 {}".format(
                    section["horizon"],
                    _signed_percent(summary["mean"]),
                    _rate(summary["win_rate"]),
                )
            )
        lines.extend(_counts_line(prefix, segments or ["无观测"], ""))
        lines.extend(_packed_pool_excess_lines(payload, sections, dual=dual))
        actions = bucket.get("actions") or {}
        action_parts = [
            f"{action}={actions[action]}"
            for action in ACTION_ORDER
            if actions.get(action)
        ]
        lines.extend(
            _counts_line(RISK_ACTION_PREFIX, action_parts or ["无"], "")
        )
    return lines


def _type_block(payload: dict, *, dual: bool = False) -> list[str]:
    """``--by-type`` 文本块：固定五组计数 + 每组各周期收益。

    组行把 ``--horizons`` 的所有周期拼在一行（``1 日 … 5 日 …``），超宽由
    ``_counts_line`` 折行；「观测 N 条」取第一个周期的有效观测数（与
    ``_source_block`` / ``_risk_block`` 同义：该周期到期可算的条数），「组内
    M 行」是该组的信号行数。空组不出现；计数行把五组（含 0）都列出来再加
    合计，方便核对各组之和等于 ``rows``。标题已写明 NULL/缺列归 unknown，
    所以不再单独印 note。
    """
    block = payload["types"]
    buckets = block["buckets"]
    counts = {bucket["type"]: bucket["n"] for bucket in buckets}
    lines = ["", TYPE_TITLE]
    parts = [f"{name}={counts.get(name, 0)}" for name in TYPE_ORDER]
    lines.extend(
        _counts_line(
            TYPE_COUNTS_PREFIX,
            parts,
            "（合计 {}）".format(sum(counts.values())),
        )
    )
    for bucket in buckets:
        sections = bucket["horizons"]
        first = sections[0] if sections else None
        prefix = "{}  观测 {} 条（组内 {} 行）  ".format(
            bucket["type"],
            first["observations"] if first is not None else 0,
            bucket["n"],
        )
        segments: list[str] = []
        for section in sections:
            summary = section["summary"]
            if section["observations"] <= 0:
                segments.append(f"{section['horizon']} 日 无观测")
                continue
            segments.append(
                "{} 日 均值 {} 胜率 {}".format(
                    section["horizon"],
                    _signed_percent(summary["mean"]),
                    _rate(summary["win_rate"]),
                )
            )
        lines.extend(_counts_line(prefix, segments or ["无观测"], ""))
        lines.extend(_packed_pool_excess_lines(payload, sections, dual=dual))
    return lines


def _composition_arm_lines(name: str, composition: dict) -> list[str]:
    """一条臂的构成行：``给了  218 行｜可买 52.7%｜类型 …｜分数 0.649``。

    ``可买`` / ``分数`` 没有值时印 ``n/a``（不拖 ``%`` / 小数位）；类型按
    ``TYPE_ORDER`` 顺序、0 个的类型不印（全部为 0 时印 ``类型 无``，正常数据
    不会走到）。整行超过 ``LINE_WIDTH`` 时按 ``｜`` 折行、续行缩进 2 列 ——
    直接 ``_clip`` 会把「分数」截掉，而那一截正是要看的东西。
    """
    head = "{}  {} 行".format(name, composition["rows"])
    counts = composition["types"]
    total = composition["rows"] or sum(counts.values())
    pieces = [
        "{} {}%".format(
            type_name, int(round(counts[type_name] * 100.0 / total))
        )
        for type_name in TYPE_ORDER
        if total and counts[type_name] > 0
    ]
    parts = [
        "可买 {}".format(_rate(composition["buyable_ratio"])),
        "类型 {}".format(" ".join(pieces) if pieces else "无"),
        "分数 {}".format(
            _plain(composition["score_mean"], COMPOSITION_SCORE_DIGITS)
        ),
    ]
    lines: list[str] = []
    current = head
    for part in parts:
        candidate = current + "｜" + part
        if _display_width(candidate) <= LINE_WIDTH or current == head:
            current = candidate
            continue
        lines.append(current)
        current = "  " + part
    lines.append(current)
    return lines


def _composition_lines(buckets) -> list[str]:
    """「两臂构成」段：标题 + 给了 / 没给 各一行；只有一臂时整段不返回。

    bucket 里没有 ``composition`` 键就整段省略 —— 这正是 ``context_report``
    的落键条件（两臂都有行），所以文本不会印出 JSON 里没有的东西。
    """
    compositions = {
        bucket["context"]: bucket["composition"]
        for bucket in buckets
        if "composition" in bucket
    }
    arms = [arm for arm in CONTEXT_COMPOSITION_ARMS if arm in compositions]
    if len(arms) < len(CONTEXT_COMPOSITION_ARMS):
        return []
    lines = ["", CONTEXT_COMPOSITION_TITLE]
    for arm in arms:
        lines.extend(_composition_arm_lines(arm, compositions[arm]))
    return lines


def _context_block(payload: dict, *, dual: bool = False) -> list[str]:
    """``--by-context`` 文本块：固定三组计数 + 每组各周期收益 + 两臂构成。

    与 ``_type_block`` 同构：组行把 ``--horizons`` 的所有周期拼在一行
    （``1 日 … 5 日 …``），超宽由 ``_counts_line`` 折行；「观测 N 条」取第一
    个周期的有效观测数（该周期到期可算的条数），「组内 M 行」是该组的信号
    行数。空组不出现；计数行把三组（含 0）都列出来再加合计，方便核对各组之
    和等于 ``rows``。标题已写明缺列 / NULL 归「未知」，所以不再单独印 note。
    末尾的「两臂构成」段只在给了 / 没给都有数据时出现（见
    ``_composition_lines``），只有一臂时整份输出与加这段之前逐字节相同。
    """
    block = payload["contexts"]
    buckets = block["buckets"]
    counts = {bucket["context"]: bucket["n"] for bucket in buckets}
    lines = ["", CONTEXT_TITLE]
    parts = [f"{name}={counts.get(name, 0)}" for name in CONTEXT_ORDER]
    lines.extend(
        _counts_line(
            CONTEXT_COUNTS_PREFIX,
            parts,
            "（合计 {}）".format(sum(counts.values())),
        )
    )
    for bucket in buckets:
        sections = bucket["horizons"]
        first = sections[0] if sections else None
        prefix = "{}  观测 {} 条（组内 {} 行）  ".format(
            bucket["context"],
            first["observations"] if first is not None else 0,
            bucket["n"],
        )
        segments: list[str] = []
        for section in sections:
            summary = section["summary"]
            if section["observations"] <= 0:
                segments.append(f"{section['horizon']} 日 无观测")
                continue
            segments.append(
                "{} 日 均值 {} 胜率 {}".format(
                    section["horizon"],
                    _signed_percent(summary["mean"]),
                    _rate(summary["win_rate"]),
                )
            )
        lines.extend(_counts_line(prefix, segments or ["无观测"], ""))
        lines.extend(_packed_pool_excess_lines(payload, sections, dual=dual))
    lines.extend(_composition_lines(buckets))
    return lines


def render_text(
    payload: dict,
    *,
    pool_bars: str | None = None,
    dual_bench: bool = False,
) -> list[str]:
    """把报告 dict 渲染成文本行；调用方再用 ``_clip`` 截到 100 列。

    ``pool_bars`` 是 ``--bench pool`` 的池内基准取数注记（集合名 + 日历末日），
    ``main`` 把真实末日传进来；直接调用（测试 / 分析器）拿不到日历时用 ``-``
    占位，集合名从 payload 的 ``bench_bars`` 推。index 模式这个参数被忽略。

    ``dual_bench`` 只配合 pool 模式：打开后六个分组块在「池内超额」行前多印
    一行「指数超额」（每个 section 的数据来自 ``index_excess``；没有数据的组
    印 ``n/a``）。默认 ``False`` 时一个字符都不多，index 模式下即使传 ``True``
    也没有任何效果。
    """
    head = f"analysis_value  信号={payload['rows']}  信号日={payload['days']}"
    if payload["since"]:
        head += f"  since={payload['since']}"
    if payload["first_day"] and payload["last_day"]:
        head += f"  {payload['first_day']} ~ {payload['last_day']}"
    lines = [head]
    # --action 的提示紧跟标题行；不过滤时 payload 里没有这个键，输出不变。
    if payload.get(PAYLOAD_ACTION_KEY):
        lines.append(ACTION_FILTER_LINE.format(payload[PAYLOAD_ACTION_KEY]))
    # 默认剔掉的分析失败行数：为 0（或 --include-failures）时 payload 里没有
    # 这个键，不打印；放在 --action 提示之后、「基准」行之前。
    if payload.get(PAYLOAD_FAILURES_KEY):
        lines.append(FAILURE_FILTER_LINE.format(payload[PAYLOAD_FAILURES_KEY]))
    # --bench pool：补一行口径说明 + 一行取数注记 + 一行配平计数。index 模式
    # payload 里没有 bench 键，一行都不打印，输出与改动前逐字节一致。
    pool_mode = payload.get(PAYLOAD_BENCH_KEY) == BENCH_POOL
    if pool_mode:
        lines.append(BENCH_POOL_LINE)
        # 取数集合 + 日历末日：这一行同时说明「为什么没到期」（冻结快照截止日）。
        lines.append(
            pool_bars
            or pool_bars_line(payload.get(PAYLOAD_BENCH_BARS_KEY))
        )
        if payload["rows"]:
            lines.append(pool_match_line(payload))
    lines.append(
        "基准 {}：{}".format(
            payload["benchmark"] or "-",
            "可用" if payload["benchmark_available"] else "不可用（超额留空）",
        )
    )
    lines.append("=" * 88)

    if payload["error"]:
        lines.append(f"错误：{payload['error']}")
        return lines
    if not payload["horizons"]:
        lines.append("没有可分析的信号（mode='real'，action 买入/持有/卖出）。")
        if "kinds" in payload:
            lines.extend(_kind_block(payload))
        if "stability" in payload:
            lines.extend(_stability_block(payload))
        if "sources" in payload:
            lines.extend(_source_block(payload, dual=dual_bench))
        if "raw_actions" in payload:
            lines.extend(_raw_action_block(payload, dual=dual_bench))
        if "regimes" in payload:
            lines.extend(_regime_block(payload, dual=dual_bench))
        if "risks" in payload:
            lines.extend(_risk_block(payload, dual=dual_bench))
        if "types" in payload:
            lines.extend(_type_block(payload, dual=dual_bench))
        if "contexts" in payload:
            lines.extend(_context_block(payload, dual=dual_bench))
        if MONTHLY_PAYLOAD_KEY in payload:
            lines.extend(_month_block(payload[MONTHLY_PAYLOAD_KEY]))
        return lines

    for section in payload["horizons"]:
        horizon = section["horizon"]
        lines.append("")
        lines.append(
            f"horizon {horizon} 交易日 · 有效观测 {section['observations']}"
        )
        if section["observations"] == 0:
            lines.append("  没有可用收益：K 线缺失或持有期尚未走完。")

        lines.append("分层均值（%）")
        lines.extend(_tier_table(section["tiers"]))

        lines.append("")
        excess_label = "同日候选池" if pool_mode else payload["benchmark"]
        if section["excess"]["available"]:
            lines.append(f"超额（相对 {excess_label}，pp）")
            lines.extend(_tier_table(section["excess"]["rows"]))
        elif pool_mode:
            lines.append(f"超额（相对 {excess_label}）：池子不可用，已跳过")
        else:
            lines.append(
                f"超额（相对 {excess_label}）：基准无 K 线，已跳过"
            )

        lines.append("")
        lines.append(
            "同日横截面 rank IC（单日 >=5 条；动作序数 买入=2/持有=1/卖出=0）"
        )
        lines.extend(_ic_table(section["ic"]))
        if MONTHLY_PAYLOAD_KEY in payload:
            blocks = [
                block for block in payload[MONTHLY_PAYLOAD_KEY]
                if isinstance(block, Mapping) and block.get("horizon") == horizon
            ]
            lines.extend(_month_block(blocks))

        lines.append("")
        lines.append("置信度分位（同日 demean，%）")
        lines.extend(_bucket_table(section["buckets"]))

    if all(section["observations"] == 0 for section in payload["horizons"]):
        lines.append("")
        lines.append("提示：没有可用 K 线，检查 Mongo daily_bars / 代码覆盖。")
    if "kinds" in payload:
        lines.extend(_kind_block(payload))
    if "stability" in payload:
        lines.extend(_stability_block(payload))
    if "sources" in payload:
        lines.extend(_source_block(payload, dual=dual_bench))
    if "raw_actions" in payload:
        lines.extend(_raw_action_block(payload, dual=dual_bench))
    if "regimes" in payload:
        lines.extend(_regime_block(payload, dual=dual_bench))
    if "risks" in payload:
        lines.extend(_risk_block(payload, dual=dual_bench))
    if "types" in payload:
        lines.extend(_type_block(payload, dual=dual_bench))
    if "contexts" in payload:
        lines.extend(_context_block(payload, dual=dual_bench))
    return lines


def _emit(lines: list[str]) -> None:
    for line in lines:
        print(_clip(line, LINE_WIDTH))


def _stderr_note(message: str) -> None:
    print(message, file=sys.stderr)


def _tolerant_streams() -> None:
    """Windows 控制台编码不一定是 UTF-8，坏字符替换掉，别让报告崩。"""
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(errors="replace")
        except (AttributeError, ValueError):
            pass


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def _horizons_arg(value: str) -> tuple[int, ...]:
    try:
        return parse_horizons(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(str(exc)) from None


def _since_arg(value: str) -> str:
    day = parse_day(value)
    if day is None:
        raise argparse.ArgumentTypeError("日期必须是 YYYY-MM-DD")
    return day


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="analysis_value",
        description="分析 signals 的 n 日收益 / 基准超额 / 同日 IC / 置信度分位",
    )
    parser.add_argument(
        "--horizons",
        type=_horizons_arg,
        default="5,10,20",
        help="持有期（交易日），逗号分隔，默认 5,10,20",
    )
    parser.add_argument(
        "--bench",
        choices=BENCH_CHOICES,
        default=BENCH_INDEX,
        help=(
            "超额基准：index = 沪深300（默认，旧口径）；pool = 同日候选池等权"
            "（当天筛选文档里的 candidates 逐只算 n 日收益再取均值，"
            "可用候选 <5 只的日子不计）。pool 模式文本多三行提示，"
            "JSON 末尾多 pool_unmatched / pool_out_of_range / pool_no_pool / "
            "bench_bars / bench 五个键"
        ),
    )
    parser.add_argument(
        "--bench-bars",
        choices=BENCH_BARS_CHOICES,
        default=BENCH_BARS_FROZEN,
        dest="bench_bars",
        help=(
            "池内基准（--bench pool）的取数集合：frozen = 冻结快照 "
            "daily_bars_frozen（默认，42.2 的 A/B/C/D 就是它，可复现）；"
            "live = 线上 daily_bars（补过数据、日期更近，但会随时间漂移）。"
            "只影响池子的日历与候选 K 线；--bench index 时忽略"
        ),
    )
    parser.add_argument(
        "--dual-bench",
        action="store_true",
        dest="dual_bench",
        help=(
            "配合 --bench pool：每个分组块在「池内超额」行前再印一行「指数超额」"
            "（同一批信号相对沪深300 的超额，pp），两行之差即该组的候选池 beta，"
            "用来分辨组间差异里有多少只是池子涨跌。只在 --bench pool 下生效；"
            "--bench index 时完全忽略（不报错、不打印、JSON 不多键）"
        ),
    )
    parser.add_argument(
        "--since",
        type=_since_arg,
        default=None,
        help="只看该日期（含）之后的信号，YYYY-MM-DD",
    )
    parser.add_argument(
        "--action",
        choices=ACTION_FILTER_CHOICES,
        default=None,
        help=(
            "只统计单一动作（买入/卖出/持有）：在进入 analyse 之前过滤，"
            "主表 / 分位 / IC / 稳定性 / 来源分组全部只算这个动作；默认不过滤"
        ),
    )
    parser.add_argument(
        "--include-failures",
        action="store_true",
        dest="include_failures",
        help=(
            "把「分析失败」占位行（reasoning 以「分析异常」开头、action=持有、"
            "confidence=0）也算进统计；默认整行剔除（它们不是决策），"
            "带这个开关时输出与旧版逐字节一致"
        ),
    )
    parser.add_argument(
        "--json",
        action="store_true",
        dest="as_json",
        help="输出固定键序的 JSON；提示走 stderr",
    )
    parser.add_argument(
        "--by-kind",
        action="store_true",
        dest="by_kind",
        help="追加按 analysis_kind（deep/fast/unknown）分组的动作分层均值与超额",
    )
    parser.add_argument(
        "--stability",
        action="store_true",
        dest="stability",
        help="追加动作稳定性：flips / runs / mean_run（全样本 + 按 analysis_kind）",
    )
    parser.add_argument(
        "--by-source",
        action="store_true",
        dest="by_source",
        help=(
            "追加按结论来源（decision_source；缺列/NULL/空串时按 reasoning "
            "推断，认不出的列值记 unknown）分组的"
            "条数 / 均值 / 胜率 / 分数分布，并对小样本组标注「样本不足」"
        ),
    )
    parser.add_argument(
        "--by-raw-action",
        action="store_true",
        dest="by_raw_action",
        help=(
            "追加按模型原始判断（raw_action；缺列/NULL 时按 reasoning 推断）"
            "分组的条数 / 均值 / 胜率 / 分数分布，推断行以「(推断)」标注"
        ),
    )
    parser.add_argument(
        "--by-regime",
        action="store_true",
        dest="by_regime",
        help=(
            "追加按信号日（created_at 前 10 位）当天大盘档位"
            "（进攻/中性/防御）分组的条数 / 均值 / 胜率 / 分数分布，"
            "取不到档位的归 unknown"
        ),
    )
    parser.add_argument(
        "--by-risk",
        action="store_true",
        dest="by_risk",
        help=(
            "追加按 signals.passed_risk（风控通过/被拦）分组的条数 / "
            "各周期均值与胜率 / 动作分布；NULL、缺列或其它取值归 unknown，"
            "老库没有这一列时整块省略"
        ),
    )
    parser.add_argument(
        "--by-type",
        action="store_true",
        dest="by_type",
        help=(
            "追加按 candidate_type（候选的 instrument_type）分组的条数 / "
            "各周期均值与胜率，顺序固定为 etf_sector、etf_broad、"
            "etf_strategy、stock、unknown；缺列、NULL、空串或非字符串归 unknown"
        ),
    )
    parser.add_argument(
        "--by-context",
        action="store_true",
        dest="by_context",
        help=(
            "追加按 signals.market_context（这次分析有没有把大盘档位交给模型）"
            "分组的条数 / 各周期均值与胜率，顺序固定为 给了、没给、未知；"
            "NULL、缺列或其它取值归未知（老库缺列时整块仍是「未知」）；"
            "给了 / 没给都有数据时再附一段「两臂构成」（行数 / 一手可买比例 / "
            "类型分布 / 分数均值）"
        ),
    )
    parser.add_argument(
        "--by-month",
        action="store_true",
        dest="by_month",
        help=(
            "追加按月切分的同日 rank IC：先按 day[:7]（YYYY-MM）分月，再对每个月"
            "单独算 IC（每月内部仍要求单日 >=5 条）；用各月均值看 IC 符号是否"
            "稳定。没有有效截面的月份保留（均值 n/a），脏 day 归 unknown 月。"
            "默认关闭，不传时输出与旧版逐字节一致"
        ),
    )
    return parser


def main(
    argv=None,
    *,
    signals_loader=None,
    series_for_factory=None,
) -> int:
    """CLI 入口；返回码：0 正常（含空数据/取数失败），2 参数非法。"""
    _tolerant_streams()
    parser = build_parser()
    try:
        args = parser.parse_args(argv)
    except SystemExit as exc:
        code = exc.code
        return code if isinstance(code, int) else 2

    try:
        horizons = parse_horizons(args.horizons)
    except ValueError as exc:
        print(f"{parser.prog}: error: {exc}", file=sys.stderr)
        return 2
    bench_mode = normalise_bench(args.bench)
    # --dual-bench 只对 pool 生效；index 模式当没传，输出与旧版逐字节一致。
    dual = bool(args.dual_bench) and bench_mode == BENCH_POOL
    # --bench-bars 只对 pool 生效；index 模式照常解析但不使用、也不告警，
    # 所以默认输出（含 --bench index）逐字节不变。
    bars_mode = normalise_bench_bars(args.bench_bars)

    loader = signals_loader or load_signals
    try:
        signals = list(loader(since=args.since))
    except Exception as exc:  # noqa: BLE001 - 数据源失败只提示，不崩
        message = f"读取信号失败：{exc}"
        payload = _empty_payload(
            args.since,
            DEFAULT_BENCHMARK,
            error=message,
            by_kind=args.by_kind,
            stability=args.stability,
            by_source=args.by_source,
            by_raw_action=args.by_raw_action,
            by_regime=args.by_regime,
            by_risk=args.by_risk,
            by_type=args.by_type,
            by_context=args.by_context,
            by_month=args.by_month,
            action=args.action,
            bench=args.bench,
            bench_bars=bars_mode,
        )
        _move_months_last(payload)
        _move_bench_last(payload)
        if args.as_json:
            print(json.dumps(payload, ensure_ascii=False, indent=2, allow_nan=False))
            _stderr_note(message)
        else:
            _emit(render_text(payload, dual_bench=dual))
        return 0

    # 「分析失败」占位行不是决策：默认在 --action 之前先整行剔掉，只留计数。
    # 计数按**全部载入行**算，所以 --action 时报的仍是「库里剔掉了多少行」；
    # 之后的 --action 过滤与 analyse() 都只看 kept，全部统计自动同口径。
    # --include-failures 时不过滤（failure_count=None → 不打印、不落键）。
    if args.include_failures:
        failure_count = None
    else:
        signals, failure_rows = split_failures(signals)
        failure_count = len(failure_rows)

    # --action：只在这里过滤一次，analyse() 之后的所有统计自动同口径。
    signals = filter_by_action(signals, args.action)

    if not signals:
        payload = _empty_payload(
            args.since,
            DEFAULT_BENCHMARK,
            by_kind=args.by_kind,
            stability=args.stability,
            by_source=args.by_source,
            by_raw_action=args.by_raw_action,
            by_regime=args.by_regime,
            by_risk=args.by_risk,
            by_type=args.by_type,
            by_context=args.by_context,
            by_month=args.by_month,
            action=args.action,
            bench=args.bench,
            bench_bars=bars_mode,
        )
        _note_failures(payload, failure_count)
        _move_months_last(payload)
        _move_bench_last(payload)
        if args.as_json:
            print(json.dumps(payload, ensure_ascii=False, indent=2, allow_nan=False))
            _stderr_note("没有可分析的信号（mode='real'，action 买入/持有/卖出）。")
        else:
            _emit(render_text(payload, dual_bench=dual))
        return 0

    factory = series_for_factory or make_series_for
    try:
        series_for = factory()
    except Exception as exc:  # noqa: BLE001 - 取数器初始化失败按无行情处理
        series_for = lambda code: None  # noqa: E731
        _stderr_note(f"K 线取数器初始化失败：{exc}")

    # pool 模式的池子是真实数据源（筛选文档 + K 线）；取不到就空池，超额留空。
    # --bench-bars live 只换池子的日历与候选 K 线（个股收益仍走上面那个取数器，
    # 与旧口径一致）；注入的取数器（测试）没有集合概念，保持原样。
    pool_means = None
    pool_series_for = series_for
    if bench_mode == BENCH_POOL:
        if bars_mode == BENCH_BARS_LIVE and series_for_factory is None:
            try:
                pool_series_for = make_series_for(collection=LIVE_BARS_COLLECTION)
            except Exception:  # noqa: BLE001 - 建不起来就退回默认集合
                pool_series_for = series_for
        pool_means = pool_means_for(
            pool_series_for,
            signals,
            horizons,
            since=args.since,
            collection=bench_bars_collection(bars_mode),
        )

    payload = analyse(
        signals,
        series_for,
        horizons=horizons,
        benchmark=DEFAULT_BENCHMARK,
        bench=bench_mode,
        bench_bars=bars_mode,
        dual_bench=dual,
        pool_means=pool_means,
        since=args.since,
        by_kind=args.by_kind,
        stability=args.stability,
        by_source=args.by_source,
        by_raw_action=args.by_raw_action,
        by_regime=args.by_regime,
        by_risk=args.by_risk,
        by_type=args.by_type,
        by_context=args.by_context,
        by_month=args.by_month,
    )
    # --action 追加在 payload 末尾（kinds/stability/sources/raw_actions/regimes
    # 之后）；--by-risk / --by-type / --by-context 同时打开时把 risks / types /
    # contexts 依次移回最后，保证 JSON 键序稳定：
    # ... regimes, action, risks, types, contexts。
    if args.action:
        payload[PAYLOAD_ACTION_KEY] = args.action
        if "risks" in payload:
            payload["risks"] = payload.pop("risks")
        if "types" in payload:
            payload["types"] = payload.pop("types")
        if "contexts" in payload:
            payload["contexts"] = payload.pop("contexts")
    # 默认口径剔掉的分析失败行数：真剔掉行时才是最后一个键（在 action 之后）。
    _note_failures(payload, failure_count)
    # --by-month 的 months 永远排在最末（failures 之后），键序稳定。
    _move_months_last(payload)
    _move_bench_last(payload)
    if args.as_json:
        print(json.dumps(payload, ensure_ascii=False, indent=2, allow_nan=False))
        if not payload["benchmark_available"]:
            _stderr_note(f"基准 {DEFAULT_BENCHMARK} 没有 K 线，超额列留空。")
        if bench_mode == BENCH_POOL and not any(
            section["excess"]["available"] for section in payload["horizons"]
        ):
            _stderr_note("同日候选池取不到（筛选文档 / K 线缺失），超额列留空。")
        if all(section["observations"] == 0 for section in payload["horizons"]):
            _stderr_note("没有可用 K 线：检查 bar_store（Mongo daily_bars）。")
    else:
        _emit(
            render_text(
                payload,
                pool_bars=pool_bars_line(
                    bars_mode,
                    getattr(pool_means, "last_day", None),
                ),
                dual_bench=dual,
            )
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
