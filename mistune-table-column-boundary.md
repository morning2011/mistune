# mistune 表格列边界分析：转义竖线、缺失单元格与列模型如何传递到 HTML

分析对象：本仓库 `src/mistune/`（包内版本号 `3.4.0`，CommonMark 0.31.2 兼容分支），表格能力由**插件** `src/mistune/plugins/table.py` 提供，并非内建语法。结论均通过阅读源码并用本地源码（`PYTHONPATH=src`、`python3 -I`）实际渲染验证，测试套件 `tests/test_plugins.py`、`tests/test_renderers.py`、`tests/test_misc.py` 共 423 项全部通过。

---

## 1. 总览：列数在解析期一次性固定，渲染期不再做列计算

表格处理分两个阶段，列模型（列数 + 每列对齐方式）完全在**块解析阶段**确定：

```
Markdown 文本
  │  BlockParser（block_parser.py）匹配 table/nptable 规则
  ▼
plugins/table.py
  ├─ _strip_pipe_table_row / _strip_table_line   行外形校验
  ├─ _split_table_cells (+ _is_escaped_pipe)     按“未转义 |”切列
  ├─ _process_thead                               生成列模型：aligns: list，长度 = 列数 N
  └─ _process_row                                 每行严格要求 N 个单元格，否则整表作废
  │  产出 token 树：table → table_head/table_body → table_row → table_cell(attrs)
  ▼
Markdown._iter_render（markdown.py:59）
  └─ 每个 table_cell 的 "text" 字段交给 InlineParser 解析（转义符在此才被消费）
  ▼
HTMLRenderer + plugins/table.py 的 render_table_*（仅 HTML 渲染器注册）
  └─ 按 token 嵌套层级直接吐 <table>/<thead>/<tbody>/<tr>/<th|td>
```

关键事实：**HTML 渲染器不做任何列数推断或补齐**。它只是递归遍历已经定形的 token 树，每个 `table_cell` 对应一个 `<th>`/`<td>`。最终 HTML 的列数 = 表头 token 化时锁定的列数；正文行只要列数不符，根本不会产生表格 token（见第 5 节）。

注册时机（`table()`，table.py:211-234）：块规则 `table`、`nptable` 以 `before="paragraph"` 注册，运行时规则序为
`fenced_code, indent_code, atx_heading, ..., blank_line, table, nptable`，段落只是 `BlockParser._parse_plain_paragraph` 的兜底。因此 fenced/indented 代码块、列表等优先级高于表格；表格匹配失败或解析返回 `None` 时，文本回落为段落（或被列表规则接管）。

两种表格语法：

| 规则 | 正则 | 行外形 |
|---|---|---|
| `table`（pipe table） | `^ {0,3}\|[^\n]*\|[ \t]*(?:\n\|$)` | 必须同时以未转义 `|` 开头和结尾（允许 0–3 空格缩进） |
| `nptable`（无外竖线） | `^ {0,3}\S[^\n]*\|[^\n]*(?:\n\|$)` | 行内至少含一个 `|`，不要求外竖线 |

---

## 2. 转义竖线 `\|` 如何参与切列

### 2.1 块级切分：只看反斜杠奇偶，不看代码跨度

`_split_table_cells`（table.py:160-170）逐字符扫描，遇到 `|` 时调用 `_is_escaped_pipe`（table.py:173-179）：向前数连续反斜杠，**奇数个反斜杠 = 转义，跳过该竖线不切分；偶数个 = 正常分隔符**。

实测：

| 片段 | `_is_escaped_pipe` 判定 | `_split_table_cells` 结果 |
|---|---|---|
| `a \| b` | 转义 | 竖线保留在单元格文本内 |
| `a \\| b`（2 个反斜杠） | 未转义 | 在竖线处切成两列 |
| `a \\\| b`（3 个反斜杠） | 转义 | 竖线保留，文本中留下一个反斜杠 |

这一步是**纯文本扫描，对内联代码跨度（backtick code span）一无所知**。因此代码跨度里的裸竖线也会被当列分隔符：

```markdown
| A | B |
| - | - |
| `a|b` | c |
```

正文行被切成 3 段（`` `a ``、``b` ``、`c`），与 2 列模型不符 → 整张表作废，渲染为段落，`<code>` 在段落的内联阶段才生成。nptable 同理，且其回落形态是「段落 + 列表」（见 5.2）。这是当前实现的一个固有边界：**想在单元格内放竖线，只有 `\|` 这一条可靠路径**；Markdown 渲染器在回写时会重新补转义（`renderers/markdown.py:305` 的 `re.sub(r"\\.|[|]", ...)` 保留已有转义、给裸 `|` 加 `\`），保证往返一致（测试 `test_table_codespan_escaped_pipes_round_trip`、`test_table_plain_escaped_pipe_round_trip`）。

### 2.2 反斜杠在两个阶段分别被处理

块级切分时反斜杠**原样保留**在单元格 `text` 中（token 里可以看到 `'raw': 'a '`、`'raw': '|'`、`'raw': ' b'` 三段文本，`|` 是独立 text token）。直到 `Markdown._iter_render`（markdown.py:64-68）把单元格文本送进 `InlineParser`，`escape` 规则（`inline_parser.py:64`，`PUNCTUATION` 来自 `string.punctuation`，含 `|`）匹配 `\|` 并经 `unescape_char` 去掉反斜杠。所以最终 HTML 单元格里呈现的是字面量 `|`：

```
| a \| b | c |  →  <td>a | b</td><td>c</td>
```

### 2.3 外竖线边界对转义是“盲”的

`_strip_pipe_table_row`（table.py:134-140）只做字面量 `startswith("|")` / `endswith("|")` 检查，**不调用 `_is_escaped_pipe`**。由此产生两个不对称后果：

1. **开头的外竖线被转义 → 不是 pipe table。** `\| A | B |` 首字符是 `\`，外形校验失败；该行也不满足 nptable（`\S` 虽能匹配 `\`，但下一行 `| - |` 与表头切分列数对不上），整体回落为段落，内联解析后 `\|` 变成字面 `|`。
2. **结尾的外竖线被转义 → 表格照常成立，但末列被“吃掉”一个字符。** 行 `| A | B \|` 字面以 `|` 结尾，校验通过后机械地砍掉首尾各一个字符，得到内部文本 ` A | B \`；内部扫描又把 `\|` 视为转义不切分，于是表头只有 2 列且末列文本是 `B \`（反斜杠在后续内联阶段保留，因为 `\` 后面是行尾而非标点）。3 个反斜杠（奇数）同理。这是边界判定与内部切分使用两套转义语义造成的怪论（quirk），文档化而非修复点。

nptable 没有外竖线概念，`_strip_table_line`（table.py:153-157）只要求行内含 `|`，所以 `a | b\|` 末尾的转义竖线正常作为单元格内容（渲染为 `b|`），列数不受影响。

---

## 3. 列模型的诞生：`_process_thead` 与 `aligns`

`_process_thead`（table.py:93-119）是唯一确定列模型的地方：

1. 分别对表头行、分隔行调用 `_split_table_cells`，得到 `headers` 与 `raw_aligns`；
2. **两者长度必须相等**，否则返回 `(None, None)`，表格不成立；
3. 逐列校验分隔单元格：`:---:`（center）、`:---`（left）、`---:`（right）、纯 `---` 或**空字符串**（`None`，无对齐）；出现任何其他字符（如 `x`）即判定“不是分隔行”，返回 `(None, None)`；
4. 生成 `table_head` token，每个表头单元格带 `attrs={"align": aligns[i], "head": True}`，并把 `aligns`（`List[Optional[str]]`，长度即列数 N）返回给正文解析复用。

因此**列数 = 表头按未转义竖线切出的单元格数 = 分隔行单元格数**，二者在表头阶段强制相等。空表头单元格、空分隔单元格都是合法的：

```markdown
| A | |        →  表头 2 列，第二列为空 <th></th>；分隔行空单元格 → align=None
| - | |
| a | b |
```

分隔行里若用转义竖线，同样按奇偶切分。`| - \| - | - |` 会被切成 3 段，与 2 列表头不等 → 整表作废为段落。

对齐信息是**按列位置**绑定的：`aligns[i]` 同时写入第 i 个表头单元格和后续每一行第 i 个正文单元格的 `attrs.align`。渲染时 `render_table_cell`（table.py:198-208）仅在 `align` 非空时输出 `style="text-align:<align>"`，`<th>` 与 `<td>` 拿到的是同一套列对齐值——这就是列方向（column direction）在 HTML 中的落点：没有 `<colgroup>`，列身份只存在于“每行同位置单元格共享同一个 align 属性”这一约定里。

---

## 4. 正文行：缺失/多出单元格如何改变呈现

### 4.1 严格等值，不做补齐也不截断

`_process_row`（table.py:122-131）首先 `len(cells) != len(aligns)` 即返回 `None`。**没有 GFM 风格的“缺失补空单元格、多余截断”逻辑**。空单元格本身合法（`| a | | c |` → 中间空 `<td></td>`；整行 `| | |` 也合法），但单元格**个数**必须精确等于 N。

### 4.2 pipe table：任何一行列数不符 → 整块降级为段落

`parse_table`（table.py:23-55）对正文行的处理：

- `_strip_pipe_table_row(line)` 返回 `None`（行不再具有外竖线外形，或遇到空行/非表格行）→ **静默结束表格**，已收集的行照常出表，剩余文本从当前位置重新走块解析。例：正文第二行少了结尾 `|`，则只有表头进表（空 `<tbody>`），该行与后续文本成为段落；
- 外形合法但 `_process_row` 返回 `None`（列数不符）→ 调用 `_parse_invalid_pipe_table`（table.py:143-150）：**向前吞掉所有连续的外竖线形行，把从原 cursor 到该位置的整块原文作为一个 paragraph token**，此前构建的表头 token 被整体丢弃。

实测矩阵（2 列模型 `| A | B |` / `| - | - |`）：

| 输入正文行 | 切列数 | 结果 |
|---|---|---|
| `\| a \|`（少 1 格） | 1 | 整表 → 单个 `<p>`，含全部三行原文 |
| `\| a \| b \| c \|`（多 1 格） | 3 | 同上，整表 → `<p>` |
| `\| a \| b \| c \|` 后再接合法行 `\| d \| e \|` | 3 | 不恢复，后续合法行一起被吞进同一个 `<p>` |
| `\| a \| b`（无结尾外竖线） | — | 表格在该行前结束（空 tbody），该行起新段落 |
| 空行 | — | 表格正常结束，空行后的段落独立解析 |

注意“作废”是**全有或全无且覆盖连续行**的：错误行之前已经解析的表头不会以残缺表格输出。`tests/fixtures/table.txt` 的 “Invalid Table”“Mismatch length” 小节固定了这些行为。

### 4.3 nptable：同样严格，但回落形态不同

`parse_nptable`（table.py:58-90）逻辑相同，但失败时**没有 `_parse_invalid_pipe_table` 式的吞并逻辑**，直接 `return None`，把决定权交还给块解析主循环（`block_parser.py:471-478`：解析方法返回假值 → 当前行进段落，cursor 推进一行）。由于 nptable 分隔行常以 `- ` 开头，下一轮往往被**列表规则**抢走：

```markdown
A | B        →  <p>A | B</p>
- | -           <ul><li>| -
a | b | c        a | b | c</li></ul>
```

另一个 nptable 不对称点：**正文行可以“少一格”而不报错**。`a |` 经 `_split_table_cells` 得到 `['a', '']`（分隔符后天然带一个尾部空串，table.py:169），恰好等于 2 列，渲染为末列空 `<td></td>`；而 pipe table 的 `| a |` 去掉外竖线后只剩 `['a']` 一列，反而作废。多出单元格在两种语法下都是致命的。

### 4.4 其他让表格提前终止或不成立的输入

- **4 空格缩进或行首 Tab**：`indent_code` 规则优先，整段变成 `<pre><code>`；3 空格以内表格规则正常受理（正则 ` {0,3}`）。
- **分隔行含非法字符**（`| - | x |`）：`_process_thead` 返回空 → pipe table 走 `_parse_invalid_pipe_table` 吞并为段落；nptable 返回 `None` 后由列表/段落接管。
- **表头与分隔行列数不等**（任一方更多/更少，含转义竖线改变切分计数的情形）：表格不成立。
- **只有表头+分隔行、零正文行**：合法，输出带空 `<tbody></tbody>` 的表格。
- **表格位于引用块/列表内**：默认规则集不含 table 规则，输出普通段落/列表项；需显式启用 `table_in_quote` / `table_in_list`（向 `block_quote_rules`、`list_rules` 插入规则），启用后在子 state 中独立完成同样的列模型构建。

---

## 5. 列模型如何传递到最终 HTML（token 管线）

### 5.1 token 树结构（AST 渲染器可直接观察）

一个 2 列、带对齐的表产出如下嵌套（`renderer="ast"` 实测）：

```
table
├─ table_head
│  └─ table_cell × N   attrs={align: "left"|"center"|"right"|None, head: True}
└─ table_body
   └─ table_row × R
      └─ table_cell × N  attrs={align: 同列 aligns[i], head: False}
```

不变量：**每个 table_row 的 table_cell 数恒等于 table_head 的 table_cell 数 N**——这不是渲染期检查出来的，而是 `_process_row` 在解析期保证的，不满足就不会有 table token。列与列之间没有任何共享对象或 `<col>` 节点，“第 i 列”只靠位置索引和相同的 `attrs.align` 体现。

### 5.2 内联解析介入的位置

`Markdown._iter_render`（markdown.py:59-69）深度优先遍历 token 树：含 `children` 的容器递归；含 `text` 的叶子（即 `table_cell`）弹出 `text`，经 `text.strip(" \r\n\t\f")` 后整体交给 `InlineParser`。单元格因此支持完整内联语法（实测 `*强调*`、`**粗体**`、链接、`` `代码` `` 均正常），同时这里也是：

- `\|` 反斜杠被 `parse_escape` 消费、输出字面 `|` 的地方；
- HTML 特殊字符被转义的地方：默认 `HTMLRenderer(escape=True)`，单元格内 `<script>` 成为 `inline_html` token 后由 `escape_raw` 转义，`& "` 等经 `text()` → `util.escape` 转义为 `&amp; &quot;`，表格上下文不引入任何 XSS 例外。

### 5.3 HTML 渲染：纯结构映射，无列逻辑

`table()` 插件只在 `md.renderer.NAME == "html"` 时注册五个渲染函数（table.py:229-234）。`HTMLRenderer.render_token`（html.py:90-107）按 token 类型取方法，把 children 渲染结果作为 `text`、`attrs` 解包为关键字参数传入：

| token | 渲染函数 | HTML 输出 |
|---|---|---|
| `table` | `render_table` | `<table>\n…</table>\n` |
| `table_head` | `render_table_head` | `<thead>\n<tr>\n…</tr>\n</thead>\n` |
| `table_body` | `render_table_body` | `<tbody>\n…</tbody>\n` |
| `table_row` | `render_table_row` | `<tr>\n…</tr>\n` |
| `table_cell` | `render_table_cell` | `head=True` → `<th>`，否则 `<td>`；`align` 非空才加 `style="text-align:…"` |

渲染期**不再读取列数、不补单元格、不重算对齐**：token 里有几个 cell 就输出几个标签，align 属性原样下放。所以“解析出的列模型怎样传递到 HTML”的答案是：**以 token 树的形状（每行列数）+ 每个 cell 的 attrs（align/head）为载体，渲染器做零逻辑的一对一结构翻译**。

### 5.4 其他渲染器的边界

- `renderers/markdown.py`（Markdown 往返）：自带 `table/table_head/table_body/table_row/table_cell` 方法，从表头 cells 反推 align 列表重写分隔行（`_render_table_delimiter`），按 token 行数重建 `| ... |` 行，并对单元格文本中的裸竖线重新反斜杠转义（2.1 节），保证输出可被再次解析为同构表格。
- `renderers/rst.py`（RST）：**没有任何 table 方法**，对表格 token 渲染会抛 `AttributeError: No renderer "'table'"`（实测）。需要表格的调用方不能使用 RST 渲染器。
- `renderer=None` / `"ast"`：不经过渲染函数，直接返回 token 字典树，列模型以数据形式完整保留。
- `plugins/speedup.py` 现为空操作兼容插件，表格不存在 C/加速路径，全部逻辑都在 `plugins/table.py` 的纯 Python 代码中。

---

## 6. 结论与排查要点清单

1. **列数由表头行与分隔行共同锁定**（切分计数必须相等），正文每行在解析期被强制要求同数列；渲染器对列数无感知、无补齐。
2. **转义判定只有“反斜杠奇偶”一条规则**（`_is_escaped_pipe`），且仅作用于行内切分；代码跨度内的裸竖线照样切列，单元格内放竖线应使用 `\|`。
3. **外竖线外形校验不感知转义**：转义首竖线 → 不是表格（回落段落）；转义尾竖线 → 表格成立但末列文本被削入反斜杠，属实现怪论。
4. **列数不符的处置按语法分叉**：pipe table 由 `_parse_invalid_pipe_table` 把连续表格形行整体吞成一个段落（全有或全无）；nptable 直接返回 `None`，逐行回落，常表现为“段落 + 列表”。
5. **行外形失效（缺外竖线、空行）是静默截断**而非错误：表格提前闭合，剩余内容重新走通用块解析，可产生“表头 + 空 tbody + 段落”的输出。
6. **列方向在 HTML 中没有 `<col>` 实体**：列身份 = 各行同位置 cell 共享的 `attrs.align`，在 `<th>/<td>` 上以 `style="text-align:…"` 表达；无对齐时连属性都不输出。
7. **作用域限制**：表格默认只在顶层块解析生效；引用块/列表内需额外注册 `table_in_quote`/`table_in_list`；RST 渲染器不支持表格；缩进 ≥4 空格或 Tab 开头会被代码块规则抢先。
8. 安全面上表格没有特殊通道：单元格内容一律经过内联解析与 HTML 转义，`escape=True`（默认）下原始 HTML 被实体化。

### 关键源码索引

| 关注点 | 位置 |
|---|---|
| 两种表格的行正则与规则注册 | `src/mistune/plugins/table.py:14-15, 226-227` |
| pipe table 解析与无效表吞并 | `src/mistune/plugins/table.py:23-55, 143-150` |
| nptable 解析与 `None` 回落 | `src/mistune/plugins/table.py:58-90` |
| 列模型/对齐生成 | `src/mistune/plugins/table.py:93-119` |
| 正文行列数强校验 | `src/mistune/plugins/table.py:122-131` |
| 外竖线剥离（转义盲区） | `src/mistune/plugins/table.py:134-140` |
| 切列与转义奇偶判定 | `src/mistune/plugins/table.py:160-179` |
| HTML 五个渲染函数 | `src/mistune/plugins/table.py:182-208` |
| 单元格 text → 内联解析 | `src/mistune/markdown.py:59-69` |
| token → 渲染方法分派 | `src/mistune/renderers/html.py:90-107` |
| Markdown 往返的竖线重转义 | `src/mistune/renderers/markdown.py:203-236, 281-306` |
| 解析失败的段落回落主循环 | `src/mistune/block_parser.py:444-483` |
| 行为固定夹具 | `tests/fixtures/table.txt`；`tests/test_renderers.py:371-394`；`tests/test_misc.py:493-496` |
