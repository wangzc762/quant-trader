# 开发备注（前端 v3「墨蓝工作台」/ 验收 / 部署）

> 适用对象：接手 `frontend/` 的人，或下一个会话里的自己。
> 记录时间：2026-11-02。所有行号对应当前 `main`，改动后请顺手更新。
> 本文只讲**踩过的坑和可复现的验证手法**，不复述业务逻辑；部署以外的运维细节见 `HANDOFF.md`。

---

## 1. 改前端的三条硬规矩

### 1.1 中文源码一律用 `edit` 改，别用 PowerShell `Set-Content`

**为什么**：`Set-Content` 在 Windows PowerShell 5.1 下会按 ANSI 写、或写出 UTF-8 **BOM**（`EF BB BF`）。BOM 混进被 nginx 直接读取的文件就会炸：`frontend/Dockerfile:10` 是

```dockerfile
COPY nginx.conf /etc/nginx/conf.d/default.conf
```

`frontend/nginx.conf` 首行是 `server {`，带 BOM 后 nginx 会把 BOM 字节并进首个指令名（`server` 前面多一个不可见字符），报 `unknown directive`、容器起不来（`docker logs quant-frontend` 可见）。已经踩过一次，别再踩。这也解释了为什么 BOM 事故总是从前端容器开始：`nginx.conf` 是**直接 COPY 进 conf.d 的**，中间没有任何转码。

**怎么做**：

- 改已有文件 → `edit` 工具（按 UTF-8 精确替换，不写 BOM）。
- 新建/整文件重写 → `write` 工具。
- 万不得已要用脚本写文件（批量替换、生成产物），**不要** `Set-Content` / `Out-File`：
  - PowerShell 6+ 才有 `-Encoding utf8NoBOM`；**5.1 没有这个值**，写了会直接报参数错误。
  - 5.1 下要无 BOM 只能用 .NET：

```powershell
$p = 'D:\project\quant-trader\frontend\nginx.conf'
$t = [IO.File]::ReadAllText($p)          # 读也别用 Get-Content -Raw 混编码
[IO.File]::WriteAllText($p, $t, [Text.UTF8Encoding]::new($false))
```

**写完必须验一次首字节**（`EF BB BF` 就是 BOM）：

```powershell
$p = 'frontend/nginx.conf'
([IO.File]::ReadAllBytes((Resolve-Path $p).Path)[0..2] | ForEach-Object { $_.ToString('X2') }) -join ' '
# 期望：73 65 72（"ser"），出现 EF BB BF 就重写
```

当前仓库里 `frontend/nginx.conf`、`frontend/index.html`、`frontend/package.json` 均已确认无 BOM，保持这样。

### 1.2 数字格式化只有一个口径：`frontend/src/utils/format.js`

不要在页面里写 `.toFixed(2)`、手拼 `¥`、`(v*100).toFixed(2)+'%'`。所有金额/比例/价格走这一个文件：

| 导出 | 行 | 语义 | 示例 |
| --- | --- | --- | --- |
| `fmtMoney(v, digits=2)` | `format.js:48` | 金额，带 `¥` | `¥1,234.56` |
| `fmtSignedMoney(v, digits=2)` | `format.js:62` | 带符号金额，零不带符号 | `+¥1,234.56` / `−¥1,234.56` / `¥0.00` |
| `fmtPct(v, digits=2)` | `format.js:76` | 比例 → 百分比（**入参是比例，不是已乘 100 的数**） | `50.00%` |
| `fmtSignedPct(v, digits=2)` | `format.js:90` | 带符号百分比 | `+1.23%` / `−1.23%` / `0.00%` |
| `fmtNum(v, digits=2)` | `format.js:104` | 纯数字，千分位，**无货币符号** | `1,234.56` |
| `fmtPrice(v, digits=2)` | `format.js:113` | 价格 = `fmtMoney` | `¥1,439.98` |
| `digitsOf(code)` | `format.js:125` | 按代码给小数位：基金 3 位、个股 2 位 | `digitsOf('510300') === 3` |

**约定（都是踩过的）**：

- 空值统一 `—`（`EMPTY`，`format.js:4`，U+2014 破折号），不是 `-`、不是空串、不是 `--`。
- 带符号变体的负号是 `−`（`MINUS`，`format.js:5`，U+2212 数学减号），**但无符号变体仍用 ASCII `-`**（`format.js:53`、`81`、`109`）。所以同一列里「盈亏 −¥1.00」和「成本 -¥1.00」符号宽度不一致是**故意的**：带符号列要和 Reconcile 的观感对齐。别为了"统一"把 U+2212 改回 `-`，也别把 `-` 全替换成 U+2212。
- 四舍五入后是 0 就不再挂符号（`isZero`，`format.js:39`），避免出现 `-0.00` / `−0.00%`。
- `fmtNum` 的 JSDoc 写着「价格：¥1,439.98」，但实现**不输出 `¥`**（`format.js:110`）——注释是旧的，要 `¥` 用 `fmtPrice`。
- 小数位兜底 `normDigits`（`format.js:16`）只接受 0–20 的整数，传 `undefined`/负数/小数 → 2 位。`Intl` 传超范围会抛 `RangeError`，别绕过它。
- 百分比**不带**千分位（`pctText`，`format.js:30`–`36` 的 `useGrouping:false`）：1234.5% 就写 `1234.50%`，不是 `1,234.50%`（后者不是常见写法）。金额才带千分位。

**已知遗留反例**（别扩散，改的时候顺手收）：`Screening.vue:184` 的 `(c.amount/10000).toFixed(0)+'万'`、`Screening.vue:185/190/191/192` 的 `?.toFixed(2)`、`Screening.vue:180` 的 `fmtPrice` 混用。表格里的量比/PE/PB/市值属"指标"不是"金额"，可以保留 `toFixed`，但同一列的小数位要一致（PE 1 位、PB 2 位、市值 1 位）。

### 1.3 类型色 / 文案只有一个来源：`frontend/src/utils/instrumentType.js`

| 导出 | 行 | 用途 |
| --- | --- | --- |
| `TYPE_META` | `instrumentType.js:3` | 六类的 `label` + `color`（v3 中间调，两两不同） |
| `typeOptions(includeHk=true)` | `instrumentType.js:28` | 下拉/图例列表，选股页传 `false`（A 股接口不含港股） |
| `screenTypeOptions()` | `instrumentType.js:38` | 选股页多选项，补 `desc` |
| `typeColorOf(val, fallback)` | `instrumentType.js:42` | 取色，未知类型回落 `#8b95a7` |
| `typeLabelOf(val)` | `instrumentType.js:46` | 取中文名，未知类型回落原值 |
| `typeStyleOf(val, withBorder)` | `instrumentType.js:55` | 内联样式：`color` + `borderColor: color+'44'` + `background: color+'11'` |

**规矩**：

- 页面里不准出现 `'#ff8a4c'`、`'港股通'`、`'行业ETF'` 这类硬编码；新增标的类型只改 `TYPE_META`。
- 六色必须两两不同：`hk` 曾经和 `etf_sector` 撞色（都是橙），现在 `hk` 是 `#22c3dd` 青、`etf_sector` 是 `#ff8a4c` 橙。加第七类时先看色相别重复。
- `typeStyleOf` 靠「6 位 hex + `'44'`/`'11'`」拼透明度，和 canvas 那条坑同源：把 `color` 换成 `rgb()`/`color-mix()` 会拼出非法值、样式静默失效。

---

## 2. 宽度与断点

### 2.1 实际阈值（`frontend/src/App.vue`，已逐条 grep 确认）

| 类 | 生效阈值 | 定义处 | 说明 |
| --- | --- | --- | --- |
| `.hide-sm` | **≤640** | `App.vue:746`（`@media (max-width:640px)`）→ `App.vue:749` | 手机收列 |
| `.hide-xs` | **≤640** | `App.vue:750`–`751` | 注释写「只有手机才收」，但和 `hide-sm` **完全等价** |
| `.hide-md` | **≤900** | `App.vue:736`–`737` | 平板收列（估值/量比等） |
| `.hide-lg` | **≤1280** | `App.vue:742`–`743` | 笔记本收列，1024–1280 段给宽表让位 |

**⚠ 最容易踩的一条：没有 480 档。** `hide-xs` 不是 480，它和 `hide-sm` 都在 640 收。`App.vue:734`、`739`、`745` 三处注释写的都是「640 / 900 / 1280 三档」，全仓也搜不到 `max-width:480px`（只有 `Logs.vue:532` 有个 `420px`，跟这套命名无关）。所以：

- 现在实际只有**三档**，`hide-xs` 是历史命名残留。
- 如果你按「xs=480」设计布局，会在 **481–640px** 区间发现列已经没了。
- 真要补 480 档：新加一个 `@media (max-width:480px)` 把 `.hide-xs` 移进去（本次只写文档，**没有改代码**）。改之前先确认没人依赖「xs 和 sm 同时收」的现状。

### 2.2 其余断点不是这套命名，别混用

`App.vue` 里还有布局级断点：**820**（`App.vue:589`，收状态条的 `.as-current`/`.as-eta`）、**1000**（`App.vue:731` 的 grid 收列、`759` 的 `.table-wrap` 横向滚动、`765` 的页头换行）、**1024**（`App.vue:1006`）、**640**（`App.vue:626`、`769`、`985`、`1034`、`1042`）。

规则：`hide-*` 只用于「收表格列」；栅格列数、页头换行、容器内边距用独立的 media query 写，不要拿 `hide-*` 去表达布局。`hide-*` 是 `display:none !important`，套在 grid 容器上会连占位一起消失。

另外两条：

- Dashboard 用内联 `style` 覆盖过 `gridTemplateColumns`，所以 `App.vue:729`–`733` 的 `!important` 是必需的，去掉后手机上仍是 5 列、横向溢出。
- 窄屏滚动交给容器：`.table-wrap { overflow-x:auto }`（`App.vue:760`），**不要**给 `<table>` 设 `display:block`（`App.vue:757`–`758` 的注释），那会让列宽计算失效、代码列被撑到半屏。

### 2.3 判「表格是否溢出」：别看 `table.scrollWidth`

**别用** `table.scrollWidth > container.clientWidth` 判溢出——会大量误报。原因：`[data-tip]::after` 气泡是

```css
[data-tip] { position:relative;cursor:default; }                    /* App.vue:714 */
[data-tip]::after { content:attr(data-tip);position:absolute;bottom:calc(100% + 9px);
  left:50%;transform:translateX(-50%);white-space:nowrap; ... opacity:0; }  /* App.vue:715 */
```

气泡的包含块就是 `[data-tip]` 自己（`:relative`），`opacity:0` 不影响布局；`white-space:nowrap` 的长提示以 `left:50%` 居中，右侧溢出部分**会计入滚动溢出区域**，把 `table.scrollWidth` 撑大。表头 `th` 上全是 `data-tip`（`Signals.vue:51`–`60`、`Screening.vue:162`–`169`），所以几乎每张宽表都会误报。

**正确的三个判据**（任选其一，建议同时打）：

1. 可见列宽之和 == `table.getBoundingClientRect().width` == `.table-wrap.clientWidth`（各自取整后允许 ±1px 误差）。
2. `document.documentElement.scrollWidth <= window.innerWidth`（整页没有横向滚动条）。
3. 容器自身：`wrap.scrollWidth - wrap.clientWidth`，只在 `.table-wrap` 有 `overflow-x:auto` 时才有意义。

现成脚本：`.shots/probe/dbg44b.js:14`–`18` 一次打 `tableScrollW / tableClientW / wrapW / wrapScrollW / hasDetail`；`audit19.js:33`、`check25b.js:41` 看 `document.documentElement.scrollWidth`。宽表收列的动机实例见 `App.vue:741` 注释：「实测 852px 表塞进 694px 容器」。

---

## 3. 可验证的验收手法

### 3.1 工具与位置

- 脚本目录：`.shots/probe/*.js`，该目录被 `.gitignore:62`（`.shots/`）忽略，**脚本不进库**，可以随手写、随手删。
- 依赖：`puppeteer-core` + 系统 Chrome，路径 `C:/Program Files/Google/Chrome/Application/chrome.exe`（`light.js:5`、`fee_fallback.js:2`、`jump30.js:3`）。`puppeteer-core` 已装在 `.shots/probe/node_modules/`，不污染 `frontend/package.json`。
- 跑法：`node .shots/probe/<name>.js`（cwd 随意，脚本里写的是绝对路径）。
- 出图：`deviceScaleFactor: 2`（`light.js:17`）让截图清晰。注意 `getBoundingClientRect()` 返回的始终是 **CSS 像素**，不受缩放影响；但截图上的坐标要 ×2。`headless:'new'` 就够，别加会改变布局尺寸的参数。

### 3.2 四宫格：1600 / 390 × 暗 / 亮

- 视口：`page.setViewport({ width: 1600, height: 1000 })` 与 `{ width: 390, height: 844, isMobile: true }`。390 必须带 `isMobile: true`，否则 media query 里的 pointer/hover 判定和真机不一致。
- 主题：`theme` 存 localStorage，键名就是 **`theme`**（`stores/theme.js:5`、`9`），值是 `'light'` / `'dark'`；`qt-theme` 是旧键，`light.js:20`–`21` 两个都写以兼容。必须在 `page.goto` **之前**用 `page.evaluateOnNewDocument()` 写，否则首帧是暗色、截出来一半亮一半暗。
- 采样：`waitUntil:'networkidle2'` 后再等 **1200ms**（`light.js:23`–`24`）。Vue 挂载、ECharts 首帧没完成时量到的宽高/颜色都是错的，这个等待不是保险，是必需。

### 3.3 造状态：拦截接口

```js
await page.setRequestInterception(true)
page.on('request', r => r.url().includes('/api/settings')
  ? r.respond({ status: 500, contentType: 'application/json', body: '{}' })
  : r.continue())
```

（原样摘自 `.shots/probe/fee_fallback.js:14`–`17`。）

- 用 `r.respond()` 造 500 / 空数组 `[]` / 缺字段的假数据，覆盖错误态、空态、超长名称、`null` 数值。
- **一定要写 `: r.continue()`**，否则所有请求悬挂，页面白屏，你还以为是代码坏了。
- 想验证"接口挂了会不会整页崩"，就拦截主接口返 500，同时监听 `page.on('pageerror')`（`fee_fallback.js:13`）收集未捕获异常。

### 3.4 判「暗/亮主题是否生效」

只看截图肉眼会把「深灰」当暗色。用计算样式：

```js
await page.evaluate(() => ({
  theme: document.documentElement.dataset.theme,        // theme.js:14 写入
  bg: getComputedStyle(document.body).backgroundColor,  // body 背景 App.vue:422
}))
```

- 暗色 `body` 背景应得 `rgb(10, 13, 19)`（`--qt-bg-page: #0a0d13`，`tokens.css:127`）。
- 亮色不能是这个值（亮色 `--qt-bg-page` 在 `tokens.css` 的 `:root` 段）。
- 只看 `data-theme` 属性不够：属性写对了但 CSS 变量没加载/被覆盖时颜色仍是错的。参考 `test19.js:83`、`round22.js:21` 的写法。

### 3.5 顺手可复用的两个探针

- `varcheck.js`：静态扫全量 `var(--x)` 是否有定义（或 JS 里带 fallback），改 tokens 后跑一次能抓出拼错的变量名。
- `audit19.js:22`–`23`：扫「`scrollWidth > clientWidth + 2` 且 `overflow !== visible` 且不是 `text-overflow:ellipsis`」的元素，找被裁掉的文字。注意排除省略号元素——那是故意的。

---

## 4. 容易误判的几处（现象 → 真相）

### 4.1 `/logs` 搜索跳转「很慢」

- **现象**：输入关键词点 `↓`，感觉卡 1 秒以上才跳过去，怀疑几千行日志渲染慢。
- **真相**：慢的是 `scrollIntoView({ behavior:'smooth' })` 的滚动动画，不是渲染。改成 `behavior:'auto'`（`Logs.vue:250`–`251`，注释就写着「smooth 在长列表里要跑 1 秒以上，翻找命中时体感像卡住」）后，**60ms 采样点已经到位**。
- **证据**：`.shots/probe/verify29.js:25`–`29`——点 `↓` 后等 60ms 读 `box.scrollTop`，返回 `movedIn60ms` / `movedBy460`；`jump30.js:21`–`26` 是 80ms 采样的同款。`logsperf.js` 单独量渲染（`wall` / `lines` / 节点数），两者别混。
- **教训**：分清「渲染慢」和「滚动动画慢」。判据是 `scrollTop` 有没有变，不是点击到"感觉到了"的墙钟时间。

### 4.2 ECharts 的 canvas 不解析 CSS 变量

- **现象**：给 ECharts 传 `'var(--qt-up)'` 或 `'color-mix(in srgb, var(--qt-accent) 30%, transparent)'`，图上那条线消失/变黑/变默认色，**控制台不报错**。
- **真相**：canvas 的 `fillStyle`/`strokeStyle` 只认具体颜色字符串（`#RGB`、`#RRGGBBAA`、`rgb()`、`rgba()`）。CSS 变量和 `color-mix()` 是 CSS 解析阶段的东西，canvas 拿到就是一串无法解析的字符，赋值被忽略——静默保留默认黑（或上一次的值），**不会报错**，所以最难查。
- **正确做法**：在 JS 里读变量、转成 hex —— `KlineChart.vue:98`–`103`：

```js
const css = (name, fallback) => {
  const v = getComputedStyle(document.documentElement).getPropertyValue(name).trim()
  return v || fallback
}
// 透明度只能拼在 6 位 hex 后面；css() 可能回 rgb(...)/color-mix(...)，非 hex 时原样返回
const withAlpha = (c, a) => (/^#[0-9a-f]{6}$/i.test(c) ? c + a : c)
```

  透明度用 **8 位 hex `#RRGGBBAA`**（如 `#635bff44`）。`rgba(var(--x), .2)` 同样无效。
- **现值**：`Stats.vue:629`、`650`、`680`（markLine `lineStyle.color`）和 `PieChart.vue:42`（`borderColor`）仍在给 ECharts 传 `color-mix(...)`，画出来是默认色——遗留问题，改的时候按上面换 hex 或走 `useChartPalette`（涨跌色已迁到调色板，`KlineChart.vue:89`）。
- **连带**：`typeStyleOf` 拼 `color+'44'` 也是同一个「必须是 6 位 hex」的前提，只不过它坏在 CSS（拼出非法颜色 → 整条声明被丢弃），不是 canvas。

### 4.3 Element Plus 曾被整包引入但零使用

- **现象**：首屏 JS 很大、首屏慢，但全站找不到一个 `<el-*>` 组件。
- **真相**：`import ElementPlus from 'element-plus'` + `app.use(ElementPlus)` 把整包（含全部组件 + 样式）打进入口，模板里 0 个 `<el-*>`。删掉后**入口 JS 少约 85%**（当时的构建产物对比）。
- **现在的状态**：`frontend/package.json:12`–`24` 无 `element-plus`；`frontend/src/main.js:1`–`13` 只 `use(createPinia())` / `use(router)`；`grep -r "<el-" frontend/src` → 0 命中；`frontend/package-lock.json` 里 0 处 `element-plus`。
- **残留**：`tokens.css:112`–`117` 还留着 `--el-*` 变量映射（`--el-border-radius-base`、`--el-text-color-primary` 等），没有依赖也无害，但**别再往里加**——那会让人以为项目还在用 Element Plus。
- **防回归**：
  - `grep -r "element-plus" frontend/src frontend/package.json`（当前 0 命中）。
  - `npm run build` 后看入口 chunk：现在 `frontend/dist/assets/index-*.js` 是 201,539 字节（≈197 KiB，hash 随构建变）。突然涨到 MB 级就是又整包引入了什么。
- **通用教训**：引入 UI 库前先数清「到底用几个组件」；一两个组件就手写或按需引入，别 `app.use()` 整包。

---

## 5. 测试

```bash
cd frontend && npm test     # = node --test "tests/**/*.test.js"（frontend/package.json:10）
```

- **不是 vitest、不是 jest、没有 jsdom**。`node --test` 直接跑纯 ESM 文件，测试里只 import `src/utils/*`，**不 mount 组件**（没有 `@vue/test-utils`）。想测组件行为只能靠第 3 节的浏览器探针。
- 当前 **78 条，全绿**（2026-11-02 实测 `tests 78 / pass 78 / fail 0`，`duration_ms ≈ 210`）。分布：

| 文件 | 条数 | 覆盖 |
| --- | --- | --- |
| `tests/format.test.js` | 15 | 金额/百分比/符号/空值/小数位/`digitsOf` |
| `tests/instrumentType.test.js` | 9 | 六类标签色、选项过滤、未知类型回落 |
| `tests/position.test.js` | 10 | 持仓字段映射与兜底 |
| `tests/trade.test.js` | 18 | 卖出校验、payload 键名、幂等键 |
| `tests/trade-buy.test.js` | 10 | 买入校验 |
| `tests/edge-cases.test.js` | 16 | 空串/非数组/字符串数字等边界 |

- **新增格式化、类型、校验逻辑必须带测试**，放对应文件。测试跑在 `node:test` 下，断言用 `node:assert/strict`；**别 import vitest 的 `expect`**，那会让文件在 `node --test` 里直接报模块找不到。
- `npm run build` **必须过**（`vite build`）。它是唯一能抓模板语法错误、未定义变量、坏 import 的门禁；只跑 `npm test` 不够，因为测试根本不加载 `.vue`。

---

## 6. 部署

`docs/` 下此前没有部署文档（本文件是第一个），所以这里给出前端最短路径；完整运维流水见根目录 `HANDOFF.md:589`–`598`，事故背景见 `DEPLOY_PHASE2.md`。

### 6.1 本地

`commit` + `push` 到 `main`。**不要**在服务器上直接改代码——下一步是 `reset --hard`，本地改动会没。

### 6.2 服务器

```bash
cd /home/wzc/code/quant-trader
git fetch origin && git reset --hard origin/main

# 只改了 frontend/ 时：
QT_CODE_VERSION=$(git rev-parse --short HEAD) docker compose build quant-frontend
QT_CODE_VERSION=$(git rev-parse --short HEAD) docker compose up -d --no-deps quant-frontend
```

- 只重建前端就**只** build/up `quant-frontend`；动了 `backend/` 要同时处理 `quant-backend`（`HANDOFF.md:591`–`594`）。
- `--no-deps` 必须留着，否则可能把 mongo / backend 一起滚动重启，交易时段别这么干。
- `QT_CODE_VERSION` 由 `quant-backend` 消费（`docker-compose.yml:17`–`20` 的 build args）；前端 Dockerfile 已声明 `ARG QT_CODE_VERSION` 并写入 `org.opencontainers.image.version` 标签，`docker inspect --format '{{index .Config.Labels "org.opencontainers.image.version"}}' quant-frontend` 可核对。版本号展示在 `/tasks` 页的后端台账（`TaskCenter.vue:78`）。
- 前端镜像结构：`frontend/Dockerfile` 多阶段，`node:20-alpine` 里 `npm run build`，产物 `/app/dist` 拷进 `nginx:1.27-alpine`，`nginx.conf` 覆盖 `conf.d/default.conf`（`frontend/Dockerfile:1`–`11`）。所以**改了 `nginx.conf` 必须重建镜像**，`docker compose restart` 不会重新 COPY。

### 6.3 验证

```bash
curl -s -o /dev/null -w '%{http_code}\n' http://192.168.2.37:8090/   # 期望 200
```

- 浏览器打开 `http://192.168.2.37:8090`，**硬刷新**（Ctrl+F5）。前端资源带 hash，正常情况下新构建会换文件名；如果强刷后还是旧界面，先确认容器是新建的（`docker compose ps quant-frontend` 看 Created/状态），再确认构建日志里 `vite build` 成功。
- 想确认拿到的是哪次构建：比对 `docker compose images` 的镜像 ID / 构建时间，或进容器看 `/usr/share/nginx/html/assets/index-*.js` 的 hash 是否变化。
- 部署后回归清单（最低限度）：1600 与 390 各开一次，暗/亮各看一屏，`/screening`、`/signals` 宽表没有横向滚动条，`/logs` 搜索跳转即时，浏览器 Console 无红色报错。

---

## 附：本文核对过的锚点

| 事实 | 位置 |
| --- | --- |
| `hide-sm` = 640 | `frontend/src/App.vue:746`, `:749` |
| `hide-xs` = 640（**不是 480**） | `frontend/src/App.vue:750`–`751` |
| `hide-md` = 900 | `frontend/src/App.vue:736`–`737` |
| `hide-lg` = 1280 | `frontend/src/App.vue:742`–`743` |
| toast 气泡绝对定位 | `frontend/src/App.vue:714`–`715` |
| `format.js` 七个导出 | `frontend/src/utils/format.js:48/62/76/90/104/113/125` |
| `instrumentType.js` 六个导出 | `frontend/src/utils/instrumentType.js:3/28/38/42/46/55` |
| `test` 脚本 = `node --test` | `frontend/package.json:10` |
| 78 条测试 / 6 个文件 | `frontend/tests/*.test.js` |
| `.shots/` 被忽略 | `.gitignore:62` |
| 部署命令原文 | `HANDOFF.md:589`–`598` |
| 端口 8090 | `docker-compose.yml:133` |
| nginx.conf 被 COPY 成站点配置 | `frontend/Dockerfile:10` |
