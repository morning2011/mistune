# mistune 目录构建与标题标识的冲突分析

分析对象：`mistune` 服务端渲染文档页时的目录（TOC）与标题锚点（`id` / `#fragment`）机制。
分析基线：分支 `task/207`（HEAD `f7ec702`），源码位于 `src/mistune/`。
文中所有输出均由 `uv run --no-sync python` 直接调用本仓库代码实测得到（Python 3.12）。

---

## 0. 结论摘要

1. **目录项与锚点在默认配置下能保持跳转关系，靠的是“单一事实源 + 分配时唯一化”两条机制**：
   - 目录项的 `href="#…"` 来自 `token["attrs"]["id"]`（`toc.py:100-101`），标题的 `id="…"` 也来自同一个字段（`renderers/html.py:154-158`）。同一字符串被拷贝到两处，因此天然对齐。
   - 自动生成的 id 走 `_HeadingIdAllocator`（`toc.py:69-91`）：先收集 `state.src` 中原始 HTML 的 `id` 和已有标题的 `id`，冲突时追加 `_1`、`_2`……；分配后立即登记，保证默认模式下 id 唯一。
2. **四类输入确实会在特定路径上破坏这个关系**，它们不是同一个环节的问题：
   - **格式化文本**：目录项的可见文字是对标题 Markdown 重新 inline 解析、再 `striptags` 得到的（`toc.py:94-101`），与 id 无关；默认 id 是序号 `toc_N`，因此“标签变了、id 不变”；但自定义 `heading_id` 常以原始文本做 slug，于是格式化标记会进入 id，且标签与 id 的清洗规则完全不同。
   - **显式标识**：已有 id 的标题不会被覆盖（`toc.py:58`、`directives/toc.py:76`），这是正确的；但分配器的“已用 id”集合来自对原文的正则扫描（`toc.py:71`，`_HTML_ID_RE` 只匹配带引号的 `id=`），既会误报（`data-id`、正文/代码里的字面 `id="…"`），也会漏报（无引号 id）；同时**只扫描顶层 token**，嵌套块中的显式 id 不在集合里。
   - **重复文本**：默认序号 id 对重复标题安全；自定义 slug 在 `add_toc_hook` 路径下 `ensure_unique=auto_heading_id` 为 `False`（`toc.py:60`），重复 slug 会产出重复 id；而 directive 路径默认 `ensure_unique=True`（`directives/toc.py:77`）——两条 API 行为不一致。
   - **嵌套块**：`add_toc_hook` 与 `TableOfContents` 都只遍历 `state.tokens` 顶层（`toc.py:49`、`directives/toc.py:65`），因此 blockquote / list / admonition 里的标题既**不进目录**，也**不分配自动 id**；它们的 DOM 层级也不参与目录层级，导航层级只由被收集标题的 `level` 序列生成（`render_toc_ul`，`toc.py:104-161`）。若用户给嵌套标题写了显式 id，还会与顶层自动 id 撞车，目录点击落到重复 id 的第一个元素上。
3. 另外三处会直接让跳转失效的边界：
   - **转义不对称**：标题 id 用 `safe_entity`（先 `unescape` 再 `escape`，`util.py:44-46`），目录 href 用 `escape`（不 `unescape`，`util.py:23-31`）。默认 id 是纯字面 `toc_N`，没问题；自定义 id 一旦含实体（`&amp;`、`&#x3c;`）就会解码后不相等。
   - **hook 顺序**：目录项保存的是 hook 执行时的 id 快照；`add_toc_hook` 之后若还有 hook 改写 id，目录里的 href 仍旧，标题锚点已变。
   - **环境耦合**：`normalize_toc_item` 用真实的 `md.inline` 在共享 `env` 上重新解析标题文本（`toc.py:96`），会提前触发脚注注册，导致正文脚注编号/顺序改变。

---

## 1. 事实基础：参与这条链路的代码

| 环节 | 代码位置 | 行为 |
| --- | --- | --- |
| 标题 token | `src/mistune/block_parser.py:188-224` | `{"type": "heading", "text": …, "attrs": {"level": …}}`，`attrs` 初始没有 `id` |
| 渲染前置 hook | `src/mistune/markdown.py:90-96` | `before_render_hooks` 在 `block.parse` 之后、`render_state` 之前依次执行 |
| 目录 hook | `src/mistune/toc.py:46-66` | 只遍历顶层 `state.tokens`；按 `min_level`/`max_level` 过滤；给缺 id 的标题分配 id；保存 `state.env["toc_items"]` |
| ID 分配器 | `src/mistune/toc.py:69-91` | `used_ids` = 原文正则扫描结果 + 传入标题的现有 id；`_unique` 追加 `_N` |
| 目录项 | `src/mistune/toc.py:94-101` | `(level, attrs["id"], striptags(渲染后的标题 HTML))` |
| 目录 HTML | `src/mistune/toc.py:104-161` | `<li><a href="#{escape(id)}">{text}</a>`，按 `level` 序列维护 `<ul>` 栈 |
| directive 版本 | `src/mistune/directives/toc.py:61-84` | 收集**所有**标题；`assign(...)` 默认去重；按区块 min/max 过滤成 `attrs["toc"]` |
| 标题输出 | `src/mistune/renderers/html.py:154-158` | `<hN id="{escape_attribute(id)}">…</hN>`，`escape_attribute = safe_entity`（`html.py:58-60`） |
| 标签清洗 | `src/mistune/util.py:76-78`、`html.py:132-137` | `striptags` 先对 `<img>` 提取 `alt` 文本，再删标签 |

关键点：**目录的“层级”和标题的“标识”是两条独立管线**，只在 `(level, id, text)` 三元组里汇合。所有冲突都来自这两条管线对同一份标题文本/属性做了不同解释。

---

## 2. 冲突分析

### 2.1 目录层级由“被收集标题的 level 序列”决定，与真实 DOM 嵌套无关

`render_toc_ul` 只看到 `(level, id, text)`，用一个 `levels` 栈把数值差转成 `<ul>` 嵌套（`toc.py:125-153`）。实测（20,000 组随机 1–6 级序列经 `HTMLParser` 校验）结构始终是良构的，但语义上的层级来自过滤后的序列：

- `# H1 / #### H4 / ## H2` → H4 嵌在 H1 下，H2 与 H4 同级（跳跃层级被压平）；
- 起始级别 `### H3 / ## H2 / # H1` → 三项平铺为兄弟；
- `add_toc_hook(min_level=2)` 时，目录的相对层级只用 2 级及以上标题的序列计算，被过滤的低级标题不占位。

这解释了“嵌套块中的标题决定导航层级”这个说法的一半：**实际上是“被收集到的标题”决定层级**。由于收集只扫顶层，blockquote/list/admonition 内的标题完全缺席：

```
# Intro
> ## Nested quote heading
- ## List heading
### deep heading
```
输出：

```html
<h1 id="toc_1">Intro</h1>
<blockquote><h2>Nested quote heading</h2></blockquote>
<ul><li><h2>List heading</h2><h3>deep heading</h3></li></ul>
```

`toc_items == [(1, 'toc_1', 'Intro')]`。嵌套标题既没有 `id`，也不在目录里，因此**不构成跳转关系**——它们不是“层级节点”，只影响视觉缩进（由 Markdown 结构本身产生）。directive 版本同样如此（`directives/toc.py:65-69`）。

> 反过来说，如果文档作者期待“侧边导航反映真实文档结构”，当前实现做不到：嵌套层级被丢弃，顶层无标题的兄弟块之间只有 level 数值关系。

### 2.2 格式化文本：标签与标识走两套清洗规则

`normalize_toc_item`（`toc.py:94-101`）做的是：

1. 取 `token["text"]`（**原始 Markdown 源文本**，不是渲染后的 children）；
2. 用 `md.inline(text, parent.env)` 重新解析成 inline tokens；
3. `md.renderer(tokens, BlockState())` 渲染；
4. `striptags(...)` 去掉标签，得到目录可见文字。

而标题的 id 来自 `attrs["id"]`。两者的关系：

| 场景 | 标题 HTML | 目录项 | 是否对齐 |
| --- | --- | --- | --- |
| 默认 id | `<h1 id="toc_1"><code>toc_1</code> literal</h1>` | `#toc_1 / "toc_1 literal"` | ✅ 序号 id 与文本无关 |
| 文本含 `**bold**`、链接、图片 | 文本保留格式标签 | `striptags` 后只剩文字；图片取其 `alt` | ✅ 仅影响可见文字 |
| 自定义 slug（`heading_id=token["text"]`） | `id="**bold**-title"`、`id="[link](https://x)"`、`id="`code`-and-*italic*"` | `#**bold**-title`，标签是 `bold title` | ⚠️ 能跳转，但 id 含 Markdown 标记；URL 中 `( ) *` 等字符与 slug 约定不符 |
| HTML 渲染器关闭原始 HTML（`escape=True`） | `<h1 id="toc_1">&lt;em&gt;H1&lt;/em&gt;</h1>` | `"&lt;em&gt;H1&lt;/em&gt;"` | ✅ 两者都保留实体文本 |
| `escape=False` + 原始 inline HTML | `<h1 id="toc_1"><em>H1</em></h1>` | `"H1"` | ✅ 标签被剥离，但 **标签抽取有注入面**（见下） |

**注意“格式化文本”真正的隐患有三处：**

**(a) 标签不是由同一渲染上下文产生的。** `md.renderer(tokens, BlockState())` 用一个全新的空状态渲染，与标题在 `render_state` 中的渲染是两次独立渲染。对纯核心语法无影响；但对依赖 `state.env` 的插件（如脚注）会触发副作用（见 2.5）。

**(b) `striptags` 对图片 `alt` 的处理是“先取 alt 再删标签”，两者顺序使得 alt 中夹带的、不完整的标签会作为字面文本留在目录里。** `util.py:73-78`：

```python
_strip_image_re = re.compile(r'<img\b[^>]*\balt=("([^"]*)"|\'([^\']*)\')[^>]*>')
def striptags(s):
    s = _strip_image_re.sub(lambda m: … alt …, s)
    return _striptags_re.sub("", s)
```

实测（`escape=False`，即允许原始 HTML 的模式）：

```
# <img alt="<b onmouseover=alert(1)//" src=x>
```

- 标题正文：原始 HTML 原样输出，alt 作为属性值被正确引用，**无害**；
- 目录：`alt` 被提取成文本 `<b onmouseover=alert(1)//`，没有闭合 `>` 不被 `_striptags_re` 匹配，`render_toc_ul` 直接拼接 → 目录项里出现**真实标签**（实测 `HTMLParser` 解析出 `('img', [('src','x'), ('onerror','alert(1)//</a')])`）。

也就是说，**同一条标题在正文里安全、在目录里却产生了注入**。这是“格式化文本 → 目录标签”这条路径与安全模型（`escape=False` 表示信任原始 HTML）之间的落差，至少属于“标签文本与正文呈现不一致”的缺陷。

**(c) 换行/空白。** 多行 setext 标题（`line one\\\nline two\n===`）与 `line one<br />\nline two` 的标签是 `"line one\nline two\n"`；非 HTML 渲染器（`MarkdownRenderer`、`RSTRenderer`）下标题的渲染结果天然带尾部 `\n`，标签就带 `\n`（实测 `'H1\n'`）。`render_toc_ul` 不做 `strip`，于是 `<a>` 文本里出现换行。这不影响 href，但会让目录文字与标题文字不相等，也会让 HTML 输出在格式化工具里出现意外换行。

### 2.3 显式标识：优先保留是对的，但“已用 id”集合不完整、不准

设计意图在 `toc.py:57-61` / `directives/toc.py:75-78`：`if not tok["attrs"].get("id")` 才分配，显式 id 永远是权威。目录项随后直接读 `attrs["id"]`，所以显式 id 的标题与目录项**总是对齐**。测试也保护了这一点（`tests/test_security_toc.py:47-60`、`:69-83`）。

问题在 `_HeadingIdAllocator.__init__`（`toc.py:70-75`）：

```python
self.used_ids = {m.group(1) or m.group(2) for m in _HTML_ID_RE.finditer(state.src)}
for token in headings:
    if value := token.get("attrs", {}).get("id"): self.used_ids.add(value)
```

实测缺陷：

1. **误报**：`_HTML_ID_RE`（`toc.py:10`）是 `\bid\s*=\s*(?:"([^"]*)"|'([^']*)')`，`\b` 对 `data-id=` 也成立，因此 `<div data-id="toc_1">` 被当作已用 id。正文文字里的字面 `id="toc_1"`、代码块里的 `<div id="toc_1">` 同样会被扫描到（实测生成 `toc_1_1`，纯粹是文本/代码，没有真实 HTML id）。后果是**锚点无谓地漂移**：同一份文档在“正文提到 `id=`”与“没有提到”两种写法下，标题 id 不同，外部链接/旧书签失效。
2. **漏报**：无引号 `<div id=toc_1>` 不匹配；`data-xid=` 因 `x` 前不是词边界而不匹配（这条是对的）。漏报会让生成 id 与真实 DOM id 重复。
3. **大小写**：`id="TOC_1"` 与生成 `toc_1` 视为不同（HTML5 中 id 区分大小写，这一点本身符合规范，但跨工具链仍可能被认为是同一锚点）。
4. **只扫顶层**：嵌套标题的显式 id 不在 `headings` 里（`headings` 只来自顶层 `state.tokens`，`toc.py:49-53`），也不被递归收集；但它在 DOM 里真实存在。实测：

```
> ## nested      ← 前置 hook 给嵌套标题写了 id="toc_1"
# top            ← TOC 自动分配 id="toc_1"
```

输出两个 `id="toc_1"`。目录只有 `top` 一项，`href="#toc_1"`，浏览器跳转到文档中**第一个**匹配元素——即不属于目录的 `nested`。这就是“嵌套块中的标题”对可跳转锚点的直接破坏：目录点击落到错误的标题上。

5. **索引被显式 id 改变**：显式 id 的标题仍占 `i` 序号，导致后续自动 id 出现“跳号”：

```html
<h1 id="explicit">A</h1>
<h1 id="toc_2">B</h1>
<h1 id="toc_3">C</h1>
```

目录项与锚点仍一一对应（都读 `attrs["id"]`），所以**跳转关系不破**；但“toc_N 的 N 等于第 N 个标题”这一隐含约定被破坏，用户按 id 猜位置会出错。directive 版本同理。

6. **顺序使显式 id 与自动 id 互相避让**，这一点反而是正确的：后出现的显式 id 若与先前自动 id 相同，先前自动 id 会被改成 `toc_1_1`（实测 `# A/# B`、第二个显式 `toc_1` → 第一个变 `toc_1_1`）；先出现的显式 id 占住名字，后面的自动 id 追加后缀（实测 `toc_2` → `toc_2_1`）。但**两条显式 id 相同**不会去重（分配器只对自动分配去重）——见 2.4。

7. **同源预扫描与 `escape` 无关**：`escape=True` 时原始 HTML 会被转义成文本（`html.py:181-184`），但扫描仍把它当作“已用 id”，同样造成无谓漂移。

### 2.4 重复文本：默认安全，自定义 slug 与 directive/hook 分叉

- **默认 `toc_N`**：与文本无关，纯序号，天然唯一；重复标题（`# A` 两次、`# **Bold**` 两次）得到 `toc_1`、`toc_2`，目录各自指向自己（实测）。
- **自定义 `heading_id`**：`add_toc_hook` 走 `id_allocator.assign(tok, value, ensure_unique=auto_heading_id)`（`toc.py:60`），而 `auto_heading_id` 仅在 `heading_id is None` 时为 `True`（`toc.py:37-44`）。传给自定义函数时**不做唯一化**。于是文本 slug（如 `lambda tok, i: tok["text"].lower()`）在 `# Same / ## Same` 下产出两个 `id="same"`，目录两个 `href="#same"`。
- **directive**：`id_allocator.assign(tok, self.generate_heading_id(tok, i))`（`directives/toc.py:77`）默认 `ensure_unique=True`，同一场景会得到 `same` / `same_1`（实测自定义子类 `generate_heading_id` 返回重复 slug 时确实变成 `same_1`）。

结果是**同一个自定义 id 策略在两条 API 下语义不同**；而且 directive 的去重会让“目录项数与标题数”仍一致，hook 下则出现多对一（点击第二个目录项跳到第一个标题）。

另一个细节：hook 的 `heading_id(token, index)` 的 `index` 是**过滤后**的序号（`toc.py:57` 的 `enumerate(headings)`，`headings` 已按 min/max 过滤），directive 的 `index` 是**全部标题**的序号（`directives/toc.py:75` 的 `enumerate(headings)`，`headings` 不过滤）。实测：`# H1 / ## H2` + `min_level=2`：

- hook：`[(2, 'toc_1', 'H2')]`（H2 是第 0 个被收集的标题）
- directive：`H2` 得到 `toc_2`（H1 占了索引 0）

如果应用把 id 当作稳定外部锚点（文档站的永久链接），切换 API 或调整 min/max 都会让 URL 漂移。

### 2.5 目录构建对渲染环境的副作用

`normalize_toc_item` 在 hook 阶段对标题文本再跑一次 inline 解析，且共享 `parent.env`（`toc.py:96`）。脚注插件在 inline 阶段写 `env["footnotes"]` / `footnote_indexes`（`plugins/footnotes.py:30-48`）。实测：

```markdown
# H1
body[^a] text
## H2[^b]
[^a]: A
[^b]: B
```

无 TOC 时：正文 `a` → 1、标题 `b` → 2。启用 `add_toc_hook` 后目录阶段先扫到 `H2[^b]`，于是 `b` → 1、`a` → 2，且脚注列表顺序互换：

```
<p>body<sup … href="#fn-2">2</sup></p>
<h2 id="toc_2">H2<sup … href="#fn-1">1</sup></h2>
…  <li id="fn-1"><p>B …</p></li>  <li id="fn-2"><p>A …</p></li>
```

同时目录标签变成 `"H21"`（`striptags` 把 `<sup>` 里的数字 1 当文本保留）。这属于“目录构建改变正文渲染结果”的耦合缺陷，虽不直接破坏锚点，但会让目录项标签与标题可见文字不一致。

其它环境相关边界：

- `renderer=None`（AST 输出）时 `normalize_toc_item` 的 `assert md.renderer is not None` 直接抛 `AssertionError`（`toc.py:97-98`）。
- `heading_id` 返回 `None` → 标题无 id，目录项 id 为 `None`，`render_toc_ul` 在 `escape(k)` 上抛 `AttributeError`（`toc.py:127`、`util.py:23`）。返回 `int` 同理。
- 非 HTML 渲染器（`MarkdownRenderer` / `RSTRenderer`）也允许挂 hook：id 会被写进 token 但渲染器忽略（`renderers/markdown.py:143-157`、`rst.py:106-110`），目录项仍能生成，但**标题没有 id 属性**，`#toc_1` 无处可跳；标签还包含 Markdown 标记或尾部换行。这是“目录 API 未按渲染器能力设限”的问题。

### 2.6 转义不对称：自定义 id 含实体时解码不相等

- 标题：`render_attrs({"id": _id})` → `escape_attribute` → `safe_entity` = `escape(unescape(v))`（`html.py:58-60`、`util.py:44-46`）。
- 目录：`'<a href="#{}">{}</a>'.format(escape(k), text)`（`toc.py:126-127`）→ 不 `unescape`。

实测（`escape=False`，`add_toc_hook(md, heading_id=lambda t,i: s)`）：

| 自定义 id | 浏览器解码后的 `id` | 解码后的 fragment | 相等 |
| --- | --- | --- | --- |
| `A & B` | `A & B` | `A & B` | ✅ |
| `a"b` / `a<b>c` | 原值 | 原值 | ✅ |
| `&amp;` | `&` | `&amp;` | ❌ |
| `&lt;` | `<` | `&lt;` | ❌ |
| `&#x3c;` | `<` | `&#x3c;` | ❌ |
| `&foo;`（未知名） | `&foo;` | `&foo;` | ✅（两边都不变） |

也就是说：**只要自定义 id 里出现“可被识别的实体”，标题锚点与目录 href 指向不同的字符串，跳转失效**。默认 `toc_N` 与“纯字面 slug”不受影响。同理，id 里含 `"`/`<`/`&` 等字面字符时，标题按属性上下文转义、href 按文本上下文转义，虽然都能解码回原值，但依赖浏览器正确解码属性/片段，属于脆弱但可用的路径。

### 2.7 hook 顺序：目录保存的是快照

`add_toc_hook` 把 `toc_hook` **append** 到 `before_render_hooks`（`toc.py:66`）。目录项里存的是执行时的 id 字符串。如果之后还有 hook 改写 id（例如“给特定标题加 `license` 锚点”），目录与标题就脱钩：

```
# 目录：href="#toc_1"
<h1 id="new-toc_1">A</h1>   ← 后置 hook 改写过
```

反过来，**前置 hook**（`insert(0, …)`）设置显式 id 则被正确尊重（`tests/test_security_toc.py:47-60` 即此场景）。因此“目录最终 HTML 能否保持跳转”依赖 id 在 TOC hook 之后不再变化；当前没有任何校验或失效标记。

### 2.8 两条 TOC API 的整体不一致

| 行为 | `add_toc_hook` (`toc.py`) | `TableOfContents` (`directives/toc.py`) |
| --- | --- | --- |
| 收集标题范围 | 仅 `min_level..max_level`（`toc.py:52`） | 全部标题（`directives/toc.py:68-69`） |
| 给谁分配 id | 仅被收集的标题；范围外标题无 id | 所有顶层标题（范围外也分配，目录再过滤，`directives/toc.py:75-83`） |
| 自定义 id 去重 | **否**（`ensure_unique=auto_heading_id`） | **是**（`assign` 默认 `ensure_unique=True`） |
| `index` 含义 | 过滤后序号 | 全部标题序号 |
| 目录位置 | 由调用方自行拼接 `render_toc_ul` | `<details class="toc">` 就地插入（`directives/toc.py:94-103`） |
| 标题标题（summary） | 无 | `render_html_toc` 直接拼 `title`，**不转义**（`directives/toc.py:94-103`）；`summary` 里的原始 HTML 会生效 |
| 非 HTML 渲染器 | 可注册，但标题无 id | 明确只在 `renderer.NAME == "html"` 时生效（`directives/toc.py:86-91`） |

实测同一文档：

```
# H1
#### H4
## H2
```

- hook（默认 1–3）：`[(1,'toc_1','H1'), (2,'toc_2','H2')]`，H4 无 id；
- directive（max 6）：H1→`toc_1`、**H4→`toc_2`**、H2→`toc_3`，目录里 H4 与 H2 成为同级兄弟。

也就是说，**“目录层级”不仅取决于文档，还取决于用哪条 API、min/max 如何设置**；而 id 是否稳定还取决于有没有并挂另一条 API。

---

## 3. 冲突矩阵

| # | 触发条件 | 症状 | 根因位置 |
| --- | --- | --- | --- |
| C1 | 标题在 blockquote/list/admonition 等嵌套块内 | 该标题不进目录、无 id；若作者手写 id，可能与顶层自动 id 重复，目录点击跳到错误元素 | `toc.py:49-53`、`directives/toc.py:65-69`；分配器不递归 |
| C2 | 正文/代码/`data-id` 中出现字面 `id="…"` | 自动 id 无谓追加 `_1`、外部锚点漂移 | `toc.py:10`、`:71` 的正则预扫描 |
| C3 | 原始 HTML 使用无引号 `id=toc_1` | 生成 id 与真实 DOM id 重复，目录可能跳到错误元素 | `_HTML_ID_RE` 只匹配引号形式 |
| C4 | 自定义 `heading_id` 基于标题文本（slug），且标题重复或含格式标记 | 重复 slug → 重复 id（hook 路径）；id 含 `**`、`[]()` 等 Markdown 标记 | `toc.py:60` 的 `ensure_unique=auto_heading_id` |
| C5 | 自定义 id 含 `&amp;` / `&#x3c;` 等实体 | 标题 id 与目录 href 解码后不相等，跳转失效 | `html.py:58-60` vs `toc.py:127` |
| C6 | 脚注/参考链接插件 + TOC hook | 脚注编号与列表顺序改变，目录标签吞进 `<sup>` 数字 | `toc.py:96` 共享 env 的二次 inline 解析 |
| C7 | 在 `add_toc_hook` 之后改 id 的 hook | 目录 href 指向旧 id，锚点不存在 | `toc.py:64`、`:66` 快照语义 |
| C8 | `escape=False` + 标题中的原始 `<img alt="…">` | 正文安全、目录标签从 alt 提取出可执行标签 | `util.py:73-78` 先 alt 后删标签 |
| C9 | 非 HTML 渲染器 + TOC hook | 目录 href 指向不存在的 id；标签含 Markdown 标记/换行 | 渲染器忽略 `attrs["id"]`；`toc.py` 未设限 |
| C10 | `min_level`/`max_level` 非默认或与 directive 混用 | 同一标题在不同 API 下 id 不同（`toc_1` vs `toc_2`、`toc_2` vs `toc_3`），永久链接漂移 | 2.8 表 |
| C11 | `heading_id` 返回 `None`/非字符串 | 渲染 `href` 抛异常 | `toc.py:100-101`、`:127` |
| C12 | `renderer=None`（AST） | `normalize_toc_item` 断言失败 | `toc.py:97-98` |
| C13 | 目录汇总标题含原始 HTML（directive） | `<summary>` 中注入 | `directives/toc.py:102` 未转义 |

---

## 4. 最终 HTML 导航如何同时保持目录项与锚点的跳转关系

结论分两层：**默认路径靠机制保证；非默认路径靠“约束 + 作者自律”保证**，当前代码没有对破坏条件做检测。

### 4.1 机制一：单一事实源（id 同时喂给标题与 href）

```python
# toc.py:94-101
def normalize_toc_item(md, token, parent=None):
    ...
    attrs = token["attrs"]
    return attrs["level"], attrs["id"], text      # ← id 从 token 拷贝

# toc.py:126-127
item = '<a href="#{}">{}</a>'.format(escape(k), text)   # ← href 直接用它

# renderers/html.py:154-158
def heading(self, text, level, **attrs):
    _id = attrs.get("id")
    rendered_attrs = self.render_attrs({"id": _id}) if _id else ""
    return "<" + tag + rendered_attrs + ">" + text + "</" + tag + ">\n"
```

因为标题与目录读取的是**同一个 dict 字段**，不存在“目录另算一个 id”的分支；哪怕 id 是从显式属性继承的、还是分配器写的、还是前置 hook 改的，`(id, href)` 都同步。这也是为什么默认模式下 `# H1/# H2/# H3` 以及 20,000 组随机 level 序列的实测中 `href` 全部命中唯一 id（`broken=[]`）。

### 4.2 机制二：分配时唯一化（避免“多目录项对一锚点”）

```python
# toc.py:70-75
self.used_ids = {扫描 state.src 的 id} ∪ {传入标题已有 id}
# toc.py:84-91
def _unique(value):
    if value not in used_ids: return value
    index = 1
    while value + "_" + str(index) in used_ids: index += 1
    return value + "_" + str(index)
```

效果（实测）：

- `<div id="toc_1"></div>` + `# title` → 标题 `toc_1_1`；
- `<div id="toc_1"></div>` + `<div id="toc_1_1"></div>` + directive → `toc_1_2`；
- 后出现的显式 id 撞上先前的自动 id → 先前自动 id 让位（`toc_1_1`）；
- 先出现的显式 id 占住名字 → 后面的自动 id 追加后缀。

这保证“**每个被收集标题的自动 id 互不相同，且不与原文扫描到的 id 冲突**”，这是目录项能各自跳到自己标题的前提。它不覆盖：自定义 slug 的重复（C4）、嵌套显式 id（C1）、无引号 id（C3）、误报导致的漂移（C2）。

### 4.3 机制三：层级与跳转解耦

`render_toc_ul` 只消费 `level` 与 `id` 两个正交维度：

- `level` → `<ul>` 栈（`toc.py:125-161`），决定导航视觉层级；
- `id` → `href="#…"`，决定点击目标。

因此“嵌套块中的标题决定导航层级”不会影响 href 的正确性——嵌套标题要么完全不出现（当前实现），要么若被收集，其 href 仍等于它自己的 id。反过来说，**层级错误不会造成跳转错误**，只造成“看起来在哪一层”与“点了去哪”不一致；跳转错误只来自同一 id 对应多个 DOM 元素，或多个目录项共享一个 id。

### 4.4 输出形态

一次完整调用的最终 HTML（默认路径、无冲突）：

```html
<h1 id="toc_1"><strong>Install</strong></h1>
<h2 id="toc_2">Install</h2>
<blockquote><h2>Quoted</h2></blockquote>     <!-- 无 id、不进目录 -->
<h1 id="toc_3">License</h1>

<ul>
<li><a href="#toc_1">Install</a>
<ul>
<li><a href="#toc_2">Install</a></li>
</ul>
</li>
<li><a href="#toc_3">License</a></li>
</ul>
```

- 目录项 1（可见文本 `Install`，来自 `striptags`）→ `#toc_1` → 加粗的 `Install` 标题；
- 目录项 2（同为 `Install`）→ `#toc_2` → 第二个 `Install` 标题（重复文本靠序号 id 区分）；
- 目录项 3 → `#toc_3` → `License`；
- blockquote 中的 `Quoted` 与目录无锚点关系。
  三者都由 `(level, id)` 生成，`<ul>` 结构与 `href` 目标互不影响。

### 4.5 保持关系的成立条件（当前实现的隐含契约）

1. `attrs["id"]` 在 TOC hook 之后**不再被改写**（C7）；
2. 自动分配路径（`heading_id=None`），或自定义 `heading_id` 自行保证唯一性与纯字面输出（C4、C5）；
3. id 不含可识别实体（C5）；含字面 `&<>"` 时可解码，但依赖浏览器（可接受）；
4. 文档中没有与自动 id 同名的嵌套显式 id / 无引号 id（C1、C3）；
5. 使用 HTML 渲染器（C9）；非 HTML 渲染器只产出目录结构，不产出锚点；
6. 不依赖“`toc_N` 的 N = 标题序号”这一隐含约定（C10）。

只要任一条件被打破，**目录项仍然生成，但 href 可能指向错误或不存在的锚点**，且渲染过程不会报错或告警。当前仓库测试只覆盖了条件 1/2 的部分子集（`tests/test_security_toc.py:28-83`、`tests/fixtures/hook_toc.txt`、`fenced_toc.txt`、`rst_toc.txt`），没有覆盖嵌套块、实体 id、自定义 slug 重复、`escape=False` 的 alt 抽取、脚注副作用。

---

## 5. 建议修复方向（按收益排序）

1. **统一两条 API 的 id 分配**（`toc.py` 与 `directives/toc.py` 共用同一个 “collect → assign → normalize” 流程）：
   - 收集阶段都递归遍历 token 树（或都只收顶层，但需明确文档）；
   - `heading_id` 的 `index` 语义统一（建议都用“全部标题序号”，保证 id 与 min/max 无关）；
   - 对自定义 id 也做 `ensure_unique`（或提供显式开关），避免 C4。
2. **用 token 树和真实 HTML 解析替代 `state.src` 正则**（C2/C3/C1）：
   - 预扫描时至少跳过代码/文本节点，正确处理无引号 id；更彻底的做法是渲染后从 HTML 提取 id，或维护一个增量 `used_ids`（在 `BlockState` 里跨 hook 共享）。
3. **id 与 href 用同一转义函数**（C5）：`render_toc_ul` 改为 `escape(safe_entity(k))` 或统一 `escape_attribute`，保证解码后恒等。
4. **目录标签走与正文一致的安全管线**（C8）：
   - `striptags` 前先按 HTML 属性语义解码 `alt`，或改为“先删除标签（含完整属性），再取图片 alt”；
   - 对 `escape=False` 的原始 inline HTML，目录标签应复用标题渲染的子串而非二次提取。
5. **避免二次 inline 解析的副作用**（C6）：为 `normalize_toc_item` 使用**独立的 `env` 副本**（例如 `dict(parent.env)` 或临时 `BlockState` 带沙箱 env），或者直接在 token 树里保存渲染后的标签文本。
6. **显式失败**（C11/C12/C13）：
   - 校验 `heading_id` 返回值（`str` 且非空），否则报清晰错误；
   - `renderer is None` 或非 HTML 渲染器时明确不支持/跳过 id 分配，而不是 assert/静默；
   - `render_html_toc` 的 `title` 做 `escape`（与 `render_admonition_title` 的既有做法一致）。
7. **文档化“锚点稳定性”契约**：说明默认 `toc_N` 依赖文档顺序、自定义 slug 需自行去重、嵌套标题不参与 TOC、TOC hook 后不得改写 id；在 `docs/directives.rst` 与 `docs/api.rst` 的 TOC 段落补充。

---

## 6. 复现实验清单

以下均已在本仓库执行（`uv run --no-sync python`）：

| 实验 | 观察 |
| --- | --- |
| `add_toc_hook` + `# A/# B/# **Bold**` | `toc_1..toc_3`，href 与 hN id 一一对应，`broken=[]` |
| `add_toc_hook(heading_id=text.lower())` + `# Same/## Same` | 两个 `id="same"`，两个 `href="#same"`（多对一） |
| directive 自定义 `generate_heading_id` 同上 | `same` / `same_1`（去重）——与 hook 分叉 |
| `heading_id` 返回 `"&amp;"` / `"&#x3c;"` | 标题 id 解码为 `&` / `<`，fragment 解码为 `&amp;` / `&#x3c;`，不相等 |
| `<div id=toc_1>`（无引号）+ 标题 | 标题仍 `toc_1`，与 DOM 重复（漏报） |
| `<div data-id="toc_1">` / 正文文字 `id="toc_1"` / 代码块内 | 标题变成 `toc_1_1`（误报） |
| blockquote/list 内 `##` 标题 | 无 id、不在 `toc_items`；手写 `id="toc_1"` 时与顶层 `toc_1` 重复 |
| 前置 hook 写 `id` | 标题 id 与目录 href 都保留该值，一致 |
| 后置 hook 改写 `id` | 目录 href 仍是旧 id，锚点不存在 |
| 脚注插件 + TOC | `fn-1/fn-2` 编号与列表顺序互换，目录标签 `"H21"` |
| `# <img alt="<b onmouseover=alert(1)//" src=x>` + `escape=False` | 目录 `<a>` 内含真实 `<img onerror>`（正文无） |
| `escape=True` + 同一输入 | 目录标签为转义文本，安全 |
| 20,000 组随机 level 序列 | `render_toc_ul` 输出始终良构（无未闭合 `<ul>/<li>`） |
| `renderer=None` / `heading_id=None` / `int` id | `AssertionError` / `AttributeError` |
| Markdown/RST 渲染器 + hook | 标题无 `id` 属性；标签含 `\n` 与 Markdown 标记 |

---

## 7. 一句话总结

目录项和标题锚点的跳转关系，在默认 `toc_N` + 顶层标题 + HTML 渲染器下由“同一个 `attrs["id"]` 字段 + 分配时唯一化”保证；一旦引入**嵌套块标题、自定义 slug、带实体的 id、显式 id 与自动 id 混用、或非 HTML 渲染器**，这两条机制各自的盲区就会让 href 与 id 脱钩——要么重复 id 让点击落到错误标题（C1/C3/C4），要么解码不相等让锚点根本不存在（C5），要么目录标签与正文呈现分叉（C8），而渲染器对此全程静默。
