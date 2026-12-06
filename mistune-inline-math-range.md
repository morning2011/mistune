# Mistune 数学节点边界分析：解析顺序、跨行范围与代码优先级

> 分析对象：本工作区中的 **mistune 3.4.0**（分支 `task/243`，快照提交 `f7ec702`），核心文件
> `src/mistune/plugins/math.py`，配合 `src/mistune/block_parser.py`、`src/mistune/inline_parser.py`、
> `src/mistune/core.py`、`src/mistune/markdown.py`、`src/mistune/_inline/delimiters.py` 与
> `src/mistune/renderers/html.py`。
>
> 场景：编辑预览启用 math 插件后，同一段编辑文本里并存四类含 `$` 的内容——
> **块数学**（`$$…$$`）、**行内数学**（`$…$`）、**美元金额**（`$51,300`、`$1.6T`、`$500`）、
> **代码片段**（`` `$x$` ``、围栏代码块中的 `$$`）。本报告依据源码逐路径推演，并用实际运行
> 输出与测试结果核对（验证记录见第 11 节）。

---

## 1. 结论速览

HTML 中一个数学节点的边界，是以下三层机制**共同**决定的，任何一层都不能单独解释全部现象：

1. **解析顺序（规则编排）**
   - 先做块解析、再对每个段落/标题文本独立做行内解析（`markdown.py:93` 与 `markdown.py:64-68`）。
   - 块规则按 `BlockParser.rules` 的顺序拼成一个交替正则；`block_math` 被插在 `list` 之前，
     但排在 `fenced_code`、`indent_code` 等代码块规则**之后**（`math.py:70`）。
   - 行内规则中 `inline_math` 被插在 `codespan` **之前**（`math.py:71`），编译后的交替顺序为
     `escape → inline_math → codespan → …`（运行时实测）。
   - 一条规则匹配失败时，游标只前进一个字符并重试（`inline_parser.py:307-312`），因此
     “这个 `$` 能不能成为数学定界符”会被反复判定。

2. **跨行范围（正则的字符类与锚点）**
   - 块数学有专门的多行分支，要求 `$$` 行首锚定、内容惰性匹配到独立一行的收尾 `$$`
     （`math.py:12-15`）。
   - 行内数学的三个分支给出三种不同的跨行宽度：
     `$$…$$` 分支的内容类 `[^$\\]` **允许换行**；`$`+反引号标记分支用 `[\s\S]*?` **任意跨行**；
     普通 `$…$` 分支用 `[^$\\\n]` **严格禁止裸换行**（`math.py:16-20`）。
   - 段落文本在进入行内解析前会被 `text.strip(" \r\n\t\f")` 去掉首尾空白与换行
     （`markdown.py:68`），所以段首/段尾换行不属于任何数学范围。

3. **代码优先级（原子区间消费）**
   - 块级：围栏代码（`` ``` `` / `~~~`）与缩进代码在块规则顺序上先于 `block_math`，
     解析器自行找到收尾围栏并吞掉整段正文（`block_parser.py:141-186`、`124-139`）。
   - 行内：`parse_codespan` 用 `DelimiterScanner.code_end` 找到**等长**反引号串后，
     直接把游标跳到代码段末尾（`inline_parser.py:214-225`、`delimiters.py:31-49`），
     代码内部的 `$` 根本不会进入数学规则的视野。
   - 这层优先级是**有条件的**：没有匹配的等长反引号时，代码规则只留下字面反引号并从其后继续扫描，
     内部的 `$…$` 反而可能被解析成数学（见 6.3）。

在 `tests/fixtures/math.txt` 新增用例所锁定的典型形态下，四类内容各得其所：

| 内容类型 | 命中的机制 | 产出 token / HTML 节点 | `$` 的最终语义 |
|---|---|---|---|
| 块数学 | 块规则 `BLOCK_MATH_PATTERN`（或容器 opt-in 后） | `block_math` → `<div class="math">$$…$$</div>` | 块级展示数学 |
| 行内数学 | 行内规则分支 I1/I2/I3 | `inline_math`（I1 产出 `block_math`）→ `<span class="math">\(…\)</span>` | 行内数学 |
| 美元金额 | 所有数学分支均不匹配，退为普通 text | 原样 `$51,300` 等文本，无 `.math` 包裹 | 货币文本 |
| 代码片段 | `codespan` / `fenced_code` / `indent_code` 原子消费 | `<code>…</code>` / `<pre><code>…</code></pre>` | 代码字面量 |

同时必须指出：货币识别靠的是**局部守卫启发式**而非语义分析。当一行内货币符号与数学对
任意交错时，惰性配对可能跨种类错配（第 9 节给出实测反例）。报告第 7、8 节把“如何保持语义”
讲到机制与边界两层。

---

## 2. 两阶段管线与规则顺序

### 2.1 块解析先行，段落文本再进行内联

`Markdown.parse` 的主流程（`src/mistune/markdown.py:71-102`）：

1. 规范化换行（`\r\n`/`\r` → `\n`），保证以 `\n` 结尾（`markdown.py:83-86`）；
2. `self.block.parse(state)` 跑块级规则，产出块 token 树（`markdown.py:93`）；
3. `render_state` → `_iter_render` 遍历时，凡是带 `text` 键的 token（段落、标题等），
   把 `text` 剥掉首尾空白后交给**行内解析器独立解析**（`markdown.py:59-68`）：

```python
elif "text" in tok:
    text = tok.pop("text")
    # avoid striping emsp or other unicode spaces
    tok["children"] = self.inline(text.strip(" \r\n\t\f"), state.env)
```

关键点：块数学 token 带的是 `raw` 键，`raw` 内容**不会**再进行内联解析；而段落 token 的
`text` 是一整段可能含多个软换行的字符串，行内数学的跨行能力完全由这条字符串上的正则决定。
这也是为什么同一段落里的软换行（编辑时的自动折行/实际换行）会影响 `$…$` 的边界。

### 2.2 规则如何拼成一个正则

`Parser.compile_sc` 把当前规则名列表按顺序拼成命名分组交替（`src/mistune/core.py:198-212`）：

```python
regex = "|".join(r"(?P<%s>%s)" % (k, self.specification[k]) for k in rules)
sc = re.compile(regex, self.sc_flag)   # InlineParser/BlockParser 的 sc_flag = re.M
```

匹配后用 `m.lastgroup` 反查命中的规则名并分派到对应解析函数（`core.py:250-254`）。
因此：

- **规则在列表中的先后就是同一位置上交替分支的尝试先后**；
- 但每条规则自身的 pattern 是一个完整子正则，内部还有自己的 `|` 分支与回溯；
- `register(..., before=name)` 通过 `Parser.insert_rule` 把新规则插到目标规则之前
  （`core.py:214-248`）。

math 插件的注册（`src/mistune/plugins/math.py:54-74`）：

```python
md.block.register("block_math", BLOCK_MATH_PATTERN, parse_block_math, before="list")  # line 70
md.inline.register("inline_math", INLINE_MATH_PATTERN, parse_inline_math, before="codespan")  # line 71
if md.renderer and md.renderer.NAME == "html":
    md.renderer.register("block_math", render_block_math)
    md.renderer.register("inline_math", render_inline_math)
```

在本工作区用 `create_markdown(plugins=["math"])` 实测的规则顺序为：

```text
inline.rules = ['escape', 'inline_math', 'codespan', 'emphasis', 'link',
                'link_close', 'auto_link', 'auto_email', 'inline_html',
                'linebreak', 'softbreak']

block.rules  = ['fenced_code', 'indent_code', 'atx_heading', 'setex_heading',
                'thematic_break', 'block_quote', 'block_math', 'list',
                'ref_link', 'raw_html', 'blank_line']
```

另有两条容易忽略的顺序事实：

- **块级容器有独立规则表**。`BlockParser` 初始化时 `block_quote_rules` 与 `list_rules`
  都是 `DEFAULT_RULES` 的副本（`block_parser.py:96-106`），插件注册只改主 `rules`。
  `math_in_quote` / `math_in_list` 分别把 `block_math` 插入这两张表（`math.py:77-84`）。
  实测未启用时 `md.block.block_quote_rules` 与 `list_rules` 均不含 `block_math`。
  所以 `> $$ … $$` 与 `- $$ … $$` 默认不会走块数学规则，而是被容器抽成子文本、
  最终由行内的 `$$` 分支兜底（见 3.3）。
- **行内快速触发字符集**由每条规则的起始字符构成（`inline_parser.py:15-39`）：
  `inline_math → {"$"}`、`codespan → {"`"}`、`escape → {"\\"}`。解析主循环先用
  `_find_fast_text_end` 跳到下一个触发字符，再在该位置 `sc.match`（`inline_parser.py:280-294`），
  普通文本以整段 text token 输出，保证性能与边界精确。

---

## 3. 块数学节点的边界

### 3.1 正则的两个分支

`BLOCK_MATH_PATTERN`（`math.py:12-15`），编译带 `re.M`，所以 `^` 既匹配字符串开头也匹配
每个换行之后：

```text
^ {0,3}\$\$(?P<math_text_single>[^\n]*?)\$\$[ \t]*(?:\n|$)
|
^ {0,3}\$\$[ \t]*\n(?P<math_text_multi>[\s\S]*?)\n\$\$[ \t]*(?:\n|$)
```

**分支 B1（单行块数学）**：

- 行首允许 0–3 个空格（与 CommonMark 块缩进一致），随后紧贴 `$$`；
- `math_text_single = [^\n]*?`：内容在**同一行内**惰性匹配任意非换行字符（可以含空格、`$`、
  反斜杠），直到遇到 `$$`；
- 收尾 `$$` 后只允许空格/制表符，然后必须是换行或字符串结束。

**分支 B2（多行块数学）**：

- 开界行：`^ {0,3}$$` + `[ \t]*`（行尾可有空白）+ 一个 `\n`；
- `math_text_multi = [\s\S]*?`：任意字符（含换行）惰性匹配；
- 收尾必须是 `\n\$\$[ \t]*(?:\n|$)`——即收尾 `$$` 必须**独占一行且顶格（不允许前导空格）**，
  其后可带空白与换行。

命中后 `parse_block_math` 取 `math_text_single`（为 `None` 时取 `math_text_multi`），
追加 `{"type": "block_math", "raw": text}` 并返回 `m.end()` 移动块游标
（`math.py:23-29`）。`raw` 是未再解析的纯数学文本。

### 3.2 块规则顺序如何与代码/段落竞争

块主循环在当前游标处 `sc.match`（`block_parser.py:456`）。由于 `fenced_code`、
`indent_code` 排在 `block_math` 前面，在同一行首位置若同时像代码块与数学块，代码规则先命中：

- 输入 `    $$\nx=1\n$$\n`（4 空格缩进）实测输出：

  ```html
  <pre><code>$$</code></pre>
  <p>x=1
  $$</p>
  ```

  即首行被 `indent_code` 规则吞成缩进代码块（`block_parser.py:124-139` 的缩进代码模式
  以 `^(?: {4}| *\t)[^\n]+` 起头），后面的行落入段落。这是**块级代码优先级高于块数学**的
  直接证据。
- 输入围栏代码内含 `$$` 与 `$a$`（```` ```\n$$\n$a$\n$$\n``` ````）实测产出
  `<pre><code>$$\n$a$\n$$\n</code></pre>`，`parse_fenced_code` 用同长度收尾围栏定位正文
  （`block_parser.py:165-186`），块数学完全不可见。
- 块数学可以**打断普通段落**：`foo\n$$\nx\n$$\n` 的 AST 是 `paragraph("foo")` +
  `block_math(raw="x")`。因为 `_parse_plain_paragraph` 逐行扫描时，一旦在某行行首发现
  任意块规则（含 `block_math`）能匹配就停止收集（`block_parser.py:502-522`，关键在 508 行
  `sc.match(state.src, pos)`），随后主循环在该位置命中块数学。

### 3.3 容易误判的三种块边界

对照 `tests/fixtures/math.txt` 的 15 个用例（由 `tests/test_plugins.py:34` 以
`create_markdown(escape=False, plugins=["math"])` 加载，并经
`tests/__init__.py:32-34` 做**逐字符精确相等**断言）：

1. **孤立的 `$$` 不成为块数学**（`math.txt:5-9`）：输入仅 `$$\n`。B1 要求同行还有收尾
   `$$`，B2 要求后面有 `\n$$` 收尾，均失败；落成段落；行内 I1 也需要一对 `$$`，
   于是输出字面 `<p>$$</p>`。
2. **`$$$$` 成为空内容块数学**（`math.txt:85-91`）：B1 中开界 `$$` 与闭界 `$$` 之间
   内容为空，`math_text_single` 捕获到空串；`parse_block_math` 只在分组为 `None` 时才回退
   到多行分组（`math.py:23-27`），空串被正常保留为 `raw=""`，渲染为
   `<div class="math">$$\n\n$$</div>`。（同理，行内 I1 对 `display_math_text=""`
   用 `is not None` 判定，也不会把空内容误判为分支未命中，见 `math.py:32-36`。）
3. **行中 `$$x$$` 走行内 I1，却渲染成块级 div**（`math.txt:93-100`）：
   `No newline $$x$$\n` 的行首是 `N`，块规则在游标 0 不匹配；整行成为段落文本
   `No newline $$x$$`（末尾换行被 strip）。行内分支 I1 命中并追加的是
   `{"type": "block_math", "raw": "x"}`（`math.py:33-36`），于是 HTML 为
   `<p>No newline <div class="math">$$\nx\n$$</div>\n</p>`——token 是块数学渲染器，
   但节点位置在段落内部（HTML 嵌套上并不合法，却是该插件的确定行为，fixture 已锁定）。

容器场景的实测差异：

- `> $$\n> foo\n> $$\n` 仅启用 `math`（未启用 `math_in_quote`）：引用抽取去掉 `> ` 前缀后，
  子状态用 `block_quote_rules`（无 `block_math`）解析 `$$\nfoo\n$$`，得到段落；行内 I1 以
  内容 `\nfoo\n` 命中，产出带换行填充的 div：

  ```html
  <blockquote>
  <p><div class="math">$$

  foo

  $$</div>
  </p>
  </blockquote>
  ```

  而启用 `plugins=["math", math_in_quote]` 后，块规则在引用子状态中直接命中，产出
  `<blockquote>\n<div class="math">$$\nfoo\n$$</div>\n</blockquote>`，`raw` 干净为 `foo`。
  列表同理（`math_in_list`）。这说明**容器内数学的边界由“是否把 block_math 插进容器规则表”
  决定**；不插时仍有行内 `$$` 分支兜底，但范围与包装不同。

---

## 4. 行内数学节点的边界

### 4.1 三个交替分支的逐段拆解

`INLINE_MATH_PATTERN`（`math.py:16-20`）是一个顶层三分支交替：

```text
\$\$(?P<display_math_text>(?:[^$\\]|\\.)*?)\$\$
|
\$(?P<backtick_math_marker>`+)(?P<backtick_math_text>[\s\S]*?)(?P=backtick_math_marker)\$
|
\$(?!\$)(?!\s)(?P<math_text>(?:[^$\\\n]|\\.)+?)\$(?!\d)
```

在解析主循环里，当游标位于一个 `$` 触发位置时，整个 `inline_math` 命名分组按上述顺序尝试
（外层交替中 `escape` 更靠前，但 escape 要求首字符是反斜杠，在 `$` 位置不参与）。

**分支 I1 —— 双美元显示数学（行内位置出现的 `$$…$$`）**

- 定界：`$$` … `$$`；
- 内容 `(?:[^$\\]|\\.)*?`：惰性重复“非 `$` 且非反斜杠的任意字符（**包含换行**）”或
  “反斜杠 + 任意非换行字符”。所以它可以跨软换行，但内容里不能出现裸 `$`
  （否则会提前遇到收尾候选），反斜杠转义的字符按 `\\.` 消耗；
- 命中后 `parse_inline_math` 发现 `display_math_text` 不是 `None`，追加的是
  **`block_math` token**（`math.py:33-36`），即用块数学渲染器输出 `<div class="math">`。

**分支 I2 —— `$` + 反引号标记的混合范围（本快照的特殊分支）**

```text
\$(?P<backtick_math_marker>`+)
(?P<backtick_math_text>[\s\S]*?)
(?P=backtick_math_marker)\$
```

- 形态：`$` 后接一串（至少一个）反引号作为**开标记**，中间是任意惰性文本
  （`[\s\S]*?` 可跨行、可含 `$`、可含反引号），然后用反向引用
  `(?P=backtick_math_marker)` 要求**相同数量**的反引号串作闭标记，最后再以 `$` 收尾；
- 命中后取 `backtick_math_text` 作为 `inline_math` 的 `raw`（`math.py:38-43`）；
- 它在 `math.txt:102-108` 被 fixture 精确锁定：

  ```text
  输入：$`a+%
  b`$
  期望：<p><span class="math">\(a+%
  b\)</span></p>
  ```

  实测 AST 为单个 `inline_math`，`raw = "a+%\nb"`——这是行内数学中**唯一被设计成
  自由跨行且内部允许 `$`** 的范围，其边界由反引号等长配对决定，而不是美元配对。
- 回溯细节：标记组 `` `+ `` 虽然贪婪，但若整分支失败会回退到更短的标记长度。实测
  `$``x`$`（开头两个反引号、结尾一个）被解释为“单反引号标记”：开标记取第一个反引号，
  第二个反引号落入内容，AST 为 `inline_math(raw="`x")`。而 `` $`a $ b`$ `` 的内容
  `a $ b` 中的 `$` 不影响边界（实测 raw 含 `$`）。

**分支 I3 —— 普通单美元行内数学（主力分支）**

```text
\$                              # 开界美元
(?!\$)                          # 开界后不能紧跟 $（把 $$ 让给 I1）
(?!\s)                          # 开界后不能是空白（拒绝 "$ x$"）
(?P<math_text>
    (?:[^$\\\n]|\\.)+?          # 内容：至少 1 个字符；不含裸 $、\、换行；
                                # 或“反斜杠+任一非换行字符”（转义序列）
)
\$                              # 闭界美元
(?!\d)                          # 闭界后不能紧跟数字（货币启发式）
```

四个边界性质由此确定：

| 守卫/量词 | 作用 | 实测例证 |
|---|---|---|
| 开界 `(?!\$)` | `$$` 起点只走 I1，避免单美元分支在双美元上误匹配 | `$$x$$` → I1/块规则 |
| 开界 `(?!\s)` | 开美元后紧邻空白则不承认数学开界 | `$ x$` → 原样 `<p>$ x$</p>` |
| 内容排除 `\n` 且 `+?` 惰性 | 普通数学**严格同行**、至少一个内容字符，并取**最早可行闭界** | `Line one $500\nLine two $600` 不匹配 |
| 转义项 `\\.` | `\$` 是内容的一部分，不充当闭界 | `$x=\$$` → `<span class="math">\(x=\$\)</span>`（fixture `math.txt:59-63`） |
| 闭界 `(?!\d)` | 闭美元后紧跟数字时，该 `$` 更像货币符号/下一金额开界，拒绝在此闭合 | `$x$5` → 原样 `$x$5`；`$51,300 … $51,300` 整体不匹配 |

注意闭界一侧**没有**空白守卫：`$x $`、`$x\t$` 都能命中，`raw` 分别为 `"x "`、`"x\t"`
（实测），尾随空白会被保留进数学内容并交给下游数学渲染器。

### 4.2 “最早可接受闭界”如何决定错配

I3 用惰性量词从开界美元向右扩展，第一个满足“后面不是数字”的 `$` 就成为闭界。正则本身
没有“这是数学对还是货币”的全局判断。因此当一行内出现三个以上 `$` 时，配对结果取决于
每个候选闭界右侧的字符：

实测输入 `Cost $5 and formula $x+1$ is here.`（三个 `$`：D1 在 `$5`，D2 在 `$x+1`
前，D3 在 `x+1` 后）的 AST：

```json
{"type": "paragraph", "children": [
  {"type": "text", "raw": "Cost "},
  {"type": "inline_math", "raw": "5 and formula "},
  {"type": "text", "raw": "x+1$ is here."}
]}
```

D1 开界后，第一个候选闭界是 D2；D2 右侧是字母 `x`，通过 `(?!\d)`，于是数学节点边界被
划在 **D1→D2**（把货币符号 D1 当成了数学开界，把 intended 的公式开界 D2 当成了闭界），
D3 沦为孤立字面美元。渲染结果：

```html
<p>Cost <span class="math">\(5 and formula \)</span>x+1$ is here.</p>
```

这是分析“边界如何被共同决定”时必须记录的行为：**顺序 + 惰性 + 尾守卫**在典型形态下正确，
在货币与数学任意交错时会产生跨语义配对（第 9 节汇总）。

---

## 5. 跨行范围对照

同一份段落文本（可能含软换行）上，三条行内分支与块分支的跨行宽度截然不同：

| 分支 | 内容量词/字符类 | 能否跨换行 | 范围内能否出现 `$` | 收尾要求 | 产出 |
|---|---|---|---|---|---|
| 块 B1 | `[^\n]*?` | 否（同行） | 能（惰性让位于同行 `$$`） | 同行 `$$` + 行尾 | `block_math` |
| 块 B2 | `[\s\S]*?` | 能 | 能 | 独立一行顶格 `$$` | `block_math` |
| 行内 I1 | `(?:[^$\\]\|\\.)*?` | **能**（`[^$\\]` 含 `\n`） | 不能（裸 `$` 即候选定界） | `$$` | `block_math` token（div） |
| 行内 I2 | `[\s\S]*?` | **能，最宽** | 能 | 等长反引号串 + `$` | `inline_math`（span） |
| 行内 I3 | `(?:[^$\\\n]\|\\.)+?` | **否** | 不能 | 同行 `$` 且其后非数字 | `inline_math`（span） |

两个跨行实测，说明“跨行”是**分支级**而非插件级属性：

- `$$\n$$\n`（块规则 B2 因收尾 `$$` 前缺少“独占行的换行+顶格”结构而失败）→ 段落 →
  I1 跨换行配对，AST 为段落内 `block_math(raw="\n")`。
- `x $$\ny $$\n`（两个 `$$` 都不在行首，块规则不介入，整段成为一个段落）→
  I1 跨两行配对，AST 为 `text("x ")` + `block_math(raw="\ny ")`。
- 对照 `Line one $500\nLine two $600`：I3 的内容类显式排除 `\n`，D1 无法越过换行到达
  第二行的 D2；而两个美元后都紧跟数字，尾守卫又封死了同行/跨行候选，于是两个金额都保持
  字面（fixture `math.txt:124-132` 的“Cross-line rejection”用例）。

此外，编辑预览里的硬换行设置（`hard_wrap=True`，把每个 `\n` 变成 `<br />`）只改变
`softbreak`/`linebreak` 的匹配与渲染（`inline_parser.py:56-59`、`113-116`），
**不改变数学正则的范围判定**。

---

## 6. 代码优先级如何切断数学边界

“代码片段包含相同分隔符”是本问题的核心冲突。mistune 用**两个层级的原子区间**解决它，
而不是靠“数学规则排在 codespan 后面”这种同位置竞争。

### 6.1 块级代码先于块数学

块规则顺序中 `fenced_code`（第 1 条）与 `indent_code`（第 2 条）都在 `block_math`
（第 7 条）之前。围栏代码的解析（`block_parser.py:141-186`）：

- 起始正则识别 3 个以上的 `` ` `` 或 `~`（允许 0–3 空格缩进）与 info 串；
- 用 `^ {0,3}` + 同种字符、**不少于开围栏长度**的收尾正则在剩余源码中搜索
  （`block_parser.py:165`）；找不到收尾时吞到文档末尾；
- 整个正文成为 `{"type": "block_code", "raw": code, "style": "fenced"}`，
  渲染为 `<pre><code …>…</code></pre>`（`html.py:169-176`）。

因此围栏/缩进代码里的 `$$`、`$a$`、甚至 info 串里的 `$`（如 ```` ```$ python ````
只得到 `class="language-$"`）都不会触发任何数学节点。实测“块数学 + 围栏代码”相邻文档
各自正确产出一个 `<div class="math">` 与一个 `<pre><code>$y$</code></pre>`。

### 6.2 行内代码：codespan 的整段游标跳跃

行内代码规则的起始规格只是 `` `{1,} ``（`inline_parser.py:66`），命中后
`parse_codespan`（`inline_parser.py:214-225`）并不在主循环里逐字符扫描代码内部，而是：

```python
marker = m.group(0)                 #  Opening run: one or more backticks
pos = m.end()
end = state.delimiters.code_end(marker, pos)
if end is None:
    state.append_token({"type": "text", "raw": marker})
    return pos                      # no closing run: marker stays literal
code = state.src[pos:end].replace("\n", " ")
if code.strip(" ") and code.startswith(" ") and code.endswith(" "):
    code = code[1:-1]               # CommonMark single-space padding trim
state.append_token({"type": "codespan", "raw": code})
return end + len(marker)             # cursor jumps past the whole span
```

`DelimiterScanner.code_end`（`delimiters.py:31-49`）把源码中所有反引号串按**长度**建索引，
返回与开标记**等长**的下一个反引号串起点。于是：

- 输入 `` Use `$x$` and `$5 and $10` here. `` 的 AST 是
  `text("Use ") → codespan("$x$") → text(" and ") → codespan("$5 and $10") → text(...)`，
  输出 `<p>Use <code>$x$</code> and <code>$5 and $10</code> here.</p>`；
- 双反引号开/闭（`` ``$x$`` ``）、三反引号（```` ```$x$``` ````）同样按等长配对成
  一个 `<code>`；
- 跨行代码 `` `a\n$b$ c` `` 中换行被规范化为空格，产出
  `<code>a $b$ c</code>`，内部美元受保护；
- 渲染时 `codespan` 用 `escape_text` 转义 `& < >`（`html.py:139-140`），`$` 不被转义、
  原样进入 `<code>`，语义上是代码字面量而非数学。

**为什么 `register(..., before="codespan")` 不是代码优先的真正原因？**
因为 `inline_math` 的三个分支都以 `$` 起头，而 `codespan` 以反引号起头，两者在同一个游标
位置不可能同时匹配；规则先后只在“同一位置多分支竞争”时才有意义。代码对内部 `$` 的屏蔽
来自 `parse_codespan` 的**区间消费 + 游标跳跃**——主循环下一次 `sc.match` 的位置已经越过
所有内部美元。`before="codespan"` 的实际作用是把数学规则放在编译交替的靠前位置，并在
I2 这种“`$` 后紧跟反引号”的形态上由数学分支优先认领（此时反引号是数学定界符的一部分，
而不是代码开标记，见 4.1-I2 与实测 `$`a`$ and `$b$`` →
`<span class="math">\(a\)</span> and <code>$b$</code>`）。

### 6.3 代码优先级的条件性：未闭合/不等长时不屏蔽

代码区间保护以“存在等长收尾反引号串”为前提。实测：

| 输入 | 输出 | 原因 |
|---|---|---|
| `` `$x$ ``（无收尾反引号） | `` <p>`<span class="math">\(x\)</span></p> `` | `code_end` 返回 `None`，开反引号作为字面 text，游标回到开标记之后，`$x$` 正常走 I3 |
| `` `$x$`` ``（单开双闭） | `` <p>`<span class="math">\(x\)</span>``</p> `` | 收尾是长度 2 的反引号串，与长度 1 的开标记不等长，代码规则不成立 |
| `` ``$x$` ``（双开单闭） | `` <p>``<span class="math">\(x\)</span>`</p> `` | 同理 |

这与 CommonMark“反引号串必须等长配对”一致，也界定了预览中“代码片段保护美元”的可靠范围：
**成对且等长的反引号区间**。

### 6.4 最前置的 escape 规则

行内规则表第一条是 `escape`，其规格 `(?:\\PUNCTUATION)+`（`inline_parser.py:64`，
`PUNCTUATION` 来自 `string.punctuation`，包含 `$`）。独立出现的 `\$` 会被 escape 规则
先消费并经 `unescape_char` 还原为字面 `$`（`inline_parser.py:164-168`），实测
`price is \$5 and \$10` → `<p>price is $5 and $10</p>`、`\$x\$` → `<p>$x$</p>`，
反斜杠不会进入数学定界。数学区间**内部**的 `\$` 则由 I3 内容中的 `\\.` 项消耗
（如 `$x=\$$`），两条路径互不冲突。

---

## 7. 四类内容在 HTML 预览中如何保持各自语义

下面把四类内容的“输入形态 → 边界裁决 → HTML 语义锚点 → 安全处理”逐条落实。

### 7.1 块数学：块级 `<div class="math">` 语义

- **典型形态**：行首（≤3 空格）`$$` 独占一行，内容跨行，顶格 `$$` 收尾；或同行
  `$$…$$`（B1）。容器内需要 `math_in_quote` / `math_in_list` 才走块规则，否则由行内
  I1 兜底（3.3）。
- **HTML 契约**（`math.py:46-47`）：

  ```python
  return '<div class="math">$$\n' + renderer.escape_attribute(text) + "\n$$</div>\n"
  ```

  即输出 `<div class="math">$$\n{内容}\n$$</div>`。`class="math"` 是预览中数学排版引擎
  （MathJax/KaTeX 类）的块级锚点，内部保留 `$$` 文本定界；节点本身是块级 `<div>`，
  不被 `<p>` 包裹（走块规则时）。
- **转义保证**：渲染用的是 `escape_attribute → safe_entity → escape(unescape(s))`
  （`html.py:58-60`、`util.py:44-47`），会转义 `& < > "`，且**不受 renderer 的
  `escape=False` 影响**。`tests/test_security_math.py:11-17` 验证
  `$$\n<script>alert(1)</script>\n$$` 中 `<script>` 被转义为
  `&lt;script&gt;...` 且输出不含裸 `<script>`；即使 `create_markdown(escape=False,
  plugins=["math"])`，`<marker>` 仍被转义（同文件 19-22 行）。

### 7.2 行内数学：`<span class="math">\(…\)</span>` 语义

- **典型形态**：同行 `$f$`、`$e_G$`、`$f(a)=f(b)$`（fixture `math.txt:49-57` 的整段
  用例逐字符通过）；`$n$th` 这种闭界后接字母的形态正常成节点（尾守卫只拦数字）；
  `$x^2$.` 闭界后接标点正常。
- **HTML 契约**（`math.py:50-51`）：

  ```python
  return r'<span class="math">\(' + renderer.escape_attribute(text) + r"\)</span>"
  ```

  即 `<span class="math">\({内容}\)</span>`——`class="math"` 加 `\( \)` 是行内数学的
  双重语义锚点；内容同样经 `safe_entity` 转义。
- 行内位置出现的 `$$…$$`（I1）与 `` $`…`$ ``（I2）分别产出 `block_math` 与
  `inline_math` token，因此前者得到 div、后者得到 span，渲染层级由 token 类型决定。
- 性能侧有线性复杂度回归测试：`"$a " * 1000` 重复开界形态断言近似线性且仍产出
  `<span class="math">`（`test_security_math.py:24-31`）。

### 7.3 美元金额：保持为普通文本，不产生数学锚点

货币语义的保持是**“数学正则主动放弃匹配”**的结果，三条独立拒识路径覆盖 fixture 中的
全部货币形态：

1. **闭界数字守卫**：`Price is $51,300 and cost is $51,300 total.` 中只有两个 `$`，
   从第一个 `$` 出发惰性找到的唯一候选闭界是第二个 `$`，而它右侧是 `5`，
   `(?!\d)` 失败；正则没有其他 `$` 可闭合 → 整条 I3 不匹配，I1/I2 也不匹配
   → 两个 `$` 都作为普通 text。精确输出（`math.txt:112-116`）：

   ```html
   <p>Price is $51,300 and cost is $51,300 total.</p>
   ```

   `The $1.6T valuation narrative.` 只有一个 `$`，根本没有闭界
   （`math.txt:118-122`）。
2. **同行范围限制**：`Line one $500\nLine two $600` 中 I3 内容类排除换行，且每个金额的
   `$` 后都紧跟数字，无法组成合法对 → 换行以 `softbreak` token 渲染为 `\n`，
   输出 `<p>Line one $500\nLine two $600</p>`（`math.txt:126-132`）。
3. **转义优先**：作者显式写 `\$` 时由 escape 规则还原为字面 `$`（6.4）。

未命中的 `$` 走普通 text token，经 `HTMLRenderer.text` 输出
（`html.py:115-118`）；`escape` 只替换 `& < >`（及可选引号），**不动 `$`**，所以金额
符号在 HTML 中逐字保留。因为外层没有 `<span class="math">` / `<div class="math">`、
也没有 `\( \)` 或 `$$` 包裹，预览的数学排版器只要以 `.math` 节点（或插件输出的定界
结构）为处理对象，就不会把金额当作公式——货币在 DOM 里就是段落文本节点的一部分，
与“价格”语义一致。

### 7.4 代码片段：`<code>` / `<pre><code>` 语义，分隔符被字面化

- 行内代码 `` `$x$` `` → `<code>$x$</code>`；含多个美元的代码
  `` `$5 and $10` `` → `<code>$5 and $10</code>`（实测）。代码内容在 token 层就是
  完整 `raw`，行内数学扫描器已被游标跳过；渲染经 `escape_text` 后仍保留 `$` 字面量。
- 块代码（围栏/缩进）中的 `$$`、`$...$` → `<pre><code>…</code></pre>`，块数学规则
  因顺序与区间消费同样不可见（6.1）。
- 代码与数学相邻时边界互不侵犯，实测 `` $a$`$b$` `` →
  `<p><span class="math">\(a\)</span><code>$b$</code></p>`；
  `` $`a`$ and `$b$` `` → 混合数学 span 与代码 code 各归其位。

### 7.5 四类语义对照总表

| 维度 | 块数学 | 行内数学 | 美元金额 | 代码片段 |
|---|---|---|---|---|
| 分隔符形态 | 行首 `$$`…`$$`（B1/B2） | `$…$` / `$$…$$` / `` $`…`$ `` | `$`+数字等，无合法对 | 反引号等长配对 / 围栏 |
| 主要裁决层 | 块规则顺序 + 块正则锚点 | 行内交替 + 守卫 + 惰性配对 | 数学分支匹配失败后回落 text | codespan/fenced/indent 原子消费 |
| 可否跨行 | B2 可 | I1/I2 可，I3 不可 | 跨线金额被 I3 行界拒识 | 行内代码换行转空格；块代码任意 |
| HTML 节点 | `<div class="math">` | `<span class="math">\(…\)</span>`（I1 为 div） | 无包裹的文本 | `<code>` / `<pre><code>` |
| 内容转义 | `safe_entity`（恒转义） | `safe_entity`（恒转义） | `text()` 常规转义，`$` 原样 | `escape_text` |
| 预览侧语义锚点 | `.math` + `$$` | `.math` + `\(\)` | 无数学锚点，按普通文本/货币渲染 | `<code>` 代码样式与等宽字体 |

---

## 8. 端到端联合判定流程（预览一次渲染的完整决策链）

把三层机制串起来，编辑预览对一段文本调用 `md(text)` 时，数学节点边界按以下链路产生：

1. **归一化与块扫描**：换行归一、末尾补 `\n`；`BlockParser.parse` 从游标 0 开始，
   在每个位置用块规则合并正则 `sc.match`（`block_parser.py:444-473`）。
2. **块级代码/数学竞争**：行首若为 ≥3 反引号/波浪围栏或 4 空格缩进，且能闭合，
   `fenced_code`/`indent_code` 先消费整段 → `block_code`；若行首是 ≤3 空格的 `$$`
   且满足 B1/B2 → `block_math`；块引用/列表先抽容器，容器内是否有块数学取决于
   `math_in_quote`/`math_in_list`；都不匹配的行被 `_parse_plain_paragraph` 收集为
   paragraph `text`（遇到后续行首块规则会提前断开）。
3. **段落进行内联**：`_iter_render` 对每个 paragraph/heading 的 `text` 做首尾空白
   strip，调用 `InlineParser`。
4. **触发字符跳转**：快速正则跳到下一个 `\`、`` ` ``、`$`、`*`、`[`、`<`、换行等
   触发位置；普通字符积累为 text token。
5. **`$` 位置的数学裁决**：在 `$` 处按 `escape → inline_math(I1→I2→I3) → codespan → …`
   的顺序尝试：
   - I1 命中 `$$…$$`（范围可跨行，遇裸 `$` 收缩）→ 生成 `block_math` token；
   - I2 命中 `$`+等长反引号+…+反引号+`$`（任意跨行）→ 生成 `inline_math` token；
   - I3 在满足开界/内容/闭界守卫时以**最早合法闭美元**收尾 → 生成 `inline_math` token；
   - 全部失败 → 主循环把当前 `$` 作为一个字面字符 text，游标 +1 后重试。
6. **反引号位置的代码裁决**：在 `` ` `` 处 codespan 先于其他非数学规则尝试
   （数学规则在该位置因首字符是 `$` 而必然失败）；找到等长收尾反引号则整段成为
   `codespan` 并跳跃游标；找不到则留字面反引号并继续扫描内部。
7. **渲染**：token 经注册的 renderer 方法输出 HTML；数学节点固定带 `class="math"` 与
   `$$`/`\(\)` 定界并做实体转义；代码节点输出 `<code>`；普通 `$` 留在文本节点。
   预览前端再按 `.math` 节点调用数学排版，代码按 `<code>` 样式展示，金额保持普通文本。

三个焦点用例的推演小结：

- `Price is $51,300 and cost is $51,300 total.` → 步骤 5 中 I3 候选闭界被
  `(?!\d)` 否决、无其他 `$` → 步骤 6/7 不产生数学节点 → 金额语义保留。
- `` Use `$x$` and `$5 and $10` here. `` → 步骤 6 两个反引号区间分别原子消费 →
  两个 `<code>`，内部美元不进入步骤 5。
- `$$\nx=1\n$$` → 步骤 2 命中 B2（`math_text_multi="x"`）→ 直接输出干净的
  `<div class="math">`，不经过行内扫描。

---

## 9. 边界与局限（分析的诚实边界）

本报告描述的是当前快照代码的**确定行为**。四类内容的语义保持建立在文法守卫覆盖的典型
形态与代码/块级隔离之上；以下交错形态超出守卫的语义理解能力，预览集成时应知晓：

1. **货币与数学在同一行任意交错会错配**（4.2 实测）：
   `Cost $5 and formula $x+1$ is here.` 被切成数学范围 `$5 and formula $`
   （raw = `5 and formula `）+ 残留文本 `x+1$`。根因是 I3 的惰性“最早合法闭界”与
   `(?!\d)` 局部守卫不区分货币符号与数学定界。fixture 的货币用例之所以正确，是因为
   其中候选闭美元恰好都被数字尾守卫封锁或根本没有配对。
2. **数学闭界后紧跟数字会被当作货币候选而拒识**：`$x$5` 整体保持字面
   （`(?!\d)` 的代价）。若编辑内容需要 `$x$` 后直接接数字，需在数字前加分隔
   （空格/标点）或转义。
3. **开美元后紧跟空白不匹配**：`$ x$` 保持字面；但闭美元前的空白会被保留进数学内容
   （`$x $` → raw `"x "`），首尾守卫并不对称。
4. **未闭合/不等长反引号不构成代码屏障**（6.3）：`` `$x$ `` 中的 `$x$` 会成为数学；
   这符合 CommonMark 代码 span 的等长配对规则，但意味着“代码片段含美元”的保护只对
   完整代码区间生效。
5. **容器默认不启用块数学**：块引用/列表中的 `$$…$$` 在仅 `plugins=["math"]` 时由
   行内 I1 兜底，输出是嵌套在 `<p>`/`<li>` 内、内容带换行填充的 div；要得到与顶层
   一致的块数学节点，需追加 `math_in_quote` / `math_in_list`。
6. **数学 HTML 的最终视觉语义依赖前端**：mistune 只产出 `<span class="math">\(…\)</span>`
   与 `<div class="math">$$…$$</div>` 并完成转义；若预览前端的数学引擎采用
   “全文自动找 `$…$`”而非只处理 `.math` 节点，理论上仍可能对未包裹的货币文本二次
   解释——那属于预览前端的配置范畴，不在 mistune 节点边界之内。

若后续要在库层面强化“金额绝不被当作数学”，可考虑的方向（仅分析建议，本次未改代码）：
在 math 之前注册货币规则或给 I3 增加更强的货币上下文守卫（如开界前为数字/货币语境、
闭界两侧空白与数字的组合约束），或在预览层对数学插件输出与代码/货币做分层渲染。

---

## 10. 验证记录

- 全量测试：`uv run pytest -q` → **1327 passed in 4.64s**（工作区源码以 `src/` 布局
  由 uv 构建到 `.venv`，运行解释器 Python 3.12.3）。
- 数学插件测试：`uv run pytest tests/test_plugins.py -k math -q` → **32 passed**；
  其中 `tests/test_plugins.py::TestPlugin1_math` 与
  `::TestPlugin2_math` 两个类显式运行 → **30 passed**，即 `math.txt` 的 15 个 example
  分别在 `create_markdown(escape=False, plugins=["math"])` 与叠加 no-op 的 `speedup`
  插件两种实例下各做一次逐字符精确断言（`tests/__init__.py:32-34`）；其余 2 个为
  `test_math_in_list`、`test_math_in_quote`。
- 安全数学测试 `tests/test_security_math.py` 全部通过（内容转义、重复开界近线性）。
- 本报告引用的所有 HTML/AST 输出均通过 `uv run python` 对当前源码实际运行核对，
  包括：四类典型形态、`math.txt` 新增的混合跨行/货币拒识/跨行拒识用例、规则顺序打印、
  AST token 转储，以及第 6、9 节的边界探针。

## 11. 关键代码索引

| 主题 | 位置 |
|---|---|
| 块/行内数学正则与解析、渲染、插件注册 | `src/mistune/plugins/math.py:12-84` |
| math fixture（块/行内/混合/货币/跨行用例） | `tests/fixtures/math.txt:1-132` |
| math 插件 fixture 装载与容器 opt-in 测试 | `tests/test_plugins.py:7-34, 54-66` |
| 数学转义与线性复杂度安全测试 | `tests/test_security_math.py:1-32` |
| 规则编译（命名分组交替）与 `before` 插入 | `src/mistune/core.py:198-248` |
| 行内主扫描循环、快速触发字符、失败逐字符前进 | `src/mistune/inline_parser.py:280-322` |
| codespan 解析与原子区间消费 | `src/mistune/inline_parser.py:214-225` |
| 反引号等长收尾索引 | `src/mistune/_inline/delimiters.py:31-49` |
| 块主循环与段落先行收集 | `src/mistune/block_parser.py:444-522` |
| 围栏/缩进代码块解析 | `src/mistune/block_parser.py:124-186, 485-500` |
| 块引用/列表子规则表选择 | `src/mistune/block_parser.py:96-106, 359-384` |
| 段落文本 strip 后送入行内解析 | `src/mistune/markdown.py:59-68` |
| HTML 转义、math/code 渲染器 | `src/mistune/renderers/html.py:58-60, 115-118, 139-140, 169-176` |
| 实体转义工具 `safe_entity` | `src/mistune/util.py:23-47` |
