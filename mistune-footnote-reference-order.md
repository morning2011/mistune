# Mistune 脚注引用顺序、编号分配与回链映射分析

- 分析对象：`0211-mistune-2-d5ce50a7`（分支 `task/211`，基线提交 `f7ec702`，Mistune 3.4.0 开发线）
- 核心文件：[`src/mistune/plugins/footnotes.py`](src/mistune/plugins/footnotes.py)
- 关联文件：[`src/mistune/markdown.py`](src/mistune/markdown.py)、[`src/mistune/core.py`](src/mistune/core.py)、[`src/mistune/util.py`](src/mistune/util.py)、[`src/mistune/renderers/html.py`](src/mistune/renderers/html.py)
- 分析日期：2026-12-06
- 验证方式：用项目本地 `src/`（Python 3.12，无第三方运行时依赖）实际渲染全部场景，并运行仓库测试套件（`pytest -q` → **1327 passed**；脚注相关用例 **21 passed**）。本文所有 HTML 输出均为实测结果。

---

## 1. 结论摘要

Mistune 脚注插件把"编号"和"回链"拆成了两层映射，二者通过一次解析内共享的 `state.env` 保持一致：

1. **编号按"正文引用首次出现的顺序"分配，与脚注定义在源文件中的位置无关。** 块解析阶段只收集定义（`ref_footnotes`），编号在随后的内联渲染阶段才分配，分配结果保存在 `footnotes`（有序键列表）与 `footnote_indexes`（键 → 0-based 序号）中。因此**定义先于正文、定义集中在文末、定义与正文交错**都不会改变编号；页尾 `<li>` 的顺序也跟随首次引用顺序，而不是定义出现顺序。
2. **同一脚注被引用多次时，编号稳定复用**：所有引用位置得到同一个 `index`，正向链接 `#fn-{n}` 都正确指向同一个页尾项目。但当前 HTML 给**每一个**引用 `<sup>` 都生成相同的 `id="fnref-{n}"`（重复 ID），而页尾只有**一个**回链 `href="#fnref-{n}"`。按 HTML 片段解析规则，该回链永远落到文档树中第一个同 ID 元素，即**第一处**引用；第 2 处及以后的引用位置没有唯一锚点，无法被页尾精确返回。这是当前导航模型在"多次引用"场景下的能力缺口。
3. **未使用的定义只留在 `ref_footnotes` 字典中**：不进入 `footnotes`、不分配编号、不生成页尾 `<li>`、不产生回链，也不会造成编号跳号。反过来，"有引用语法但没有定义"的 `[^key]` 不被识别为脚注，按普通文本原样输出。
4. **引用顺序变化时**（同一组脚注、仅调整正文引用次序），编号会按新的首次引用序重新排列（例如 `a,b,c` → 编号 A=1/B=2/C=3；改成 `c,b,a` → C=1/B=2/A=3）。这是"顺序引用制"脚注的固有语义。单次渲染内，正文引用 token 的 `attrs.index` 与页尾项目的 `attrs.index` 都从同一张 `footnote_indexes` 推导，因此**编号分配与 HTML 渲染严格一致**，不会出现正文编号与页尾编号错位。
5. 若要在引用顺序变化时**同时**满足"编号稳定"与"每个引用位置可返回"，正确做法是**编号层维持现有键→序号映射不变，新增一个"引用出现（occurrence）"层**：为每次引用分配全局唯一锚点 `fnref-{n}-{j}` 并在 `env` 中记录 `key → [锚点…]`，页尾为每一处出现渲染独立回链。本文第 8 节给出了经实测验证的原型实现：三种目标场景 + 顺序置换下所有 ID 唯一、所有正向/反向锚点均可解析，且键的编号稳定性与现状完全一致。
6. 分析中还发现一个同源的时序边界：**脚注正文内部引用了一个从未在正文出现过的键时**，该键在页尾渲染阶段才被追加编号，而页尾项目列表在此之前已按快照构建，会产生指向不存在的 `fn-{n}` 的悬空链接（实测复现，见 8.4）。

---

## 2. 实现路径：三阶段状态机

### 2.1 插件注册

`footnotes(md)` 在 [`footnotes.py:124-167`](src/mistune/plugins/footnotes.py#L124-L167) 中注册四样东西：

| 注册项 | 位置 | 作用 |
|---|---|---|
| 内联规则 `footnote` | `footnotes.py:149-154`，`before="link"` | 匹配 `[^key]`，解析为 `footnote_ref` token 或字面文本 |
| 块规则 `ref_footnote` | `footnotes.py:155-160`，`before="ref_link"` | 匹配 `[^key]: 定义文本`，收集定义 |
| `after_render_hooks` | `footnotes.py:161` | 主文档渲染完成后构建并追加页尾 `<section>` |
| HTML 渲染方法 | `footnotes.py:163-166` | 注册 `footnote_ref` / `footnote_item` / `footnotes` 的 HTML 输出 |

语法正则（[`footnotes.py:18-27`](src/mistune/plugins/footnotes.py#L18-L27)）有两个关键约束：

- 键标签 `_FOOTNOTE_LABEL = r"(?:[^\\\[\]\s]|\\.){1,500}"` **不允许空白字符**，所以 `[^foo]`、`[^Foo]` 可匹配，而 `[^ FOO ]` 不会匹配（实测按字面输出）。
- 定义正则 `REF_FOOTNOTE` 允许 0–4 空格前导，并通过反向引用 `(?P=footnote_lead) {1,4}(?! )` 捕获同前导下的缩进续行（支持多段、代码块、引用块等脚注内容，对应夹具 `tests/fixtures/footnotes.txt` 中多个用例）。

### 2.2 阶段一：块解析收集定义（不分配编号）

`Markdown.parse` 的执行顺序是（[`markdown.py:88-102`](src/mistune/markdown.py#L88-L102)）：

```text
state.process(s)                 # 行切分
before_parse_hooks
self.block.parse(state)           # ← 阶段一：块规则全部跑完
before_render_hooks
result = self.render_state(state) # ← 阶段二：内联解析 + HTML 渲染
after_render_hooks                # ← 阶段三：脚注页尾钩子
```

块规则命中定义时调用 `parse_ref_footnote`（[`footnotes.py:51-60`](src/mistune/plugins/footnotes.py#L51-L60)）：

```python
key = unikey(m.group("footnote_key"))
if key not in ref:                 # 同名定义先到先得
    ref[key] = m.group("footnote_text")
    state.env["ref_footnotes"] = ref
return m.end()
```

此阶段只写 `env["ref_footnotes"]: Dict[归一化键, 定义原文]`，**不涉及任何编号**。因为 `block.parse` 会顺序扫描整篇文档，所以无论定义出现在正文引用之前还是之后，阶段一结束时所有定义都已收集完毕。这正是"定义先于正文"不会造成问题的根本原因：内联引用判定时查表所需的 `ref_footnotes` 已经完整。

键归一化 `unikey`（[`util.py:49-52`](src/mistune/util.py#L49-L52)）做空白折叠后 `.lower().upper()`，因此 `[^Foo]`、`[^foo]` 与定义 `[^FOO]` 视为同一个键（实测三者中前两个正确指向同一脚注，带空格的写法因正则不匹配而保留字面量）。

### 2.3 阶段二：内联渲染时分配编号

`render_state` → `_iter_render` 是一个生成器（[`markdown.py:53-69`](src/mistune/markdown.py#L53-L69)）：遇到带 `text` 的块 token（通常是段落），就调用 `self.inline(text, state.env)` 做内联解析。脚注引用的编号就在 `parse_inline_footnote`（[`footnotes.py:30-48`](src/mistune/plugins/footnotes.py#L30-L48)）中分配：

```python
key = unikey(m.group("footnote_key"))
ref = state.env.get("ref_footnotes")
if ref and key in ref:                 # 准入条件：必须存在定义
    notes = state.env.get("footnotes") or []
    indexes = state.env.get("footnote_indexes")
    if not indexes:                    # 惰性建立 key -> 0-based 序号
        indexes = {note_key: i for i, note_key in enumerate(notes)}
        state.env["footnote_indexes"] = indexes
    if key not in indexes:             # 新键：追加到首次引用序列表
        notes.append(key)
        indexes[key] = len(notes) - 1
        state.env["footnotes"] = notes
    state.append_token({"type": "footnote_ref", "raw": key,
                        "attrs": {"index": indexes[key] + 1}})  # 1-based
else:
    state.append_token({"type": "text", "raw": m.group(0)})     # 无定义→字面文本
```

要点：

- **编号真值是 `footnote_indexes[key] + 1`**，在引用 token 的 `attrs.index` 中固化；渲染器 `render_footnote_ref`（[`footnotes.py:103-106`](src/mistune/plugins/footnotes.py#L103-L106)）只使用这个 index 生成可见数字、`id="fnref-{i}"` 和 `href="#fn-{i}"`，函数参数里的 `key` 并不参与输出。
- `footnotes`（键的有序列表）与 `footnote_indexes`（键→序号）在同一个 `if key not in indexes` 分支里**成对更新**，此后只被读取，因此二者不可能失配。
- 重复引用同一键时不再改状态，直接复用 `indexes[key]`——这是"同一脚注多次引用时编号稳定"的机制。
- 成员判断刻意走 `key not in indexes`（字典）而非 `key not in notes`（列表）。测试 [`tests/test_security_footnotes.py`](tests/test_security_footnotes.py) 用一个 `__contains__` 直接抛 `AssertionError` 的 `list` 哨兵（`_NoMembershipList`）强制保证这一点，并断言新键 `SECOND` 得到 `index: 2`、两张表同步增长。

### 2.4 阶段三：钩子构建页尾项目

主文档 HTML 渲染完成后，`md_footnotes_hook`（[`footnotes.py:89-100`](src/mistune/plugins/footnotes.py#L89-L100)）运行：

```python
notes = state.env.get("footnotes")
if not notes:
    return result                      # 没有任何被引用的脚注 → 不输出页尾
children = [parse_footnote_item(md.block, k, i + 1, state)
            for i, k in enumerate(notes)]          # 页尾顺序 = 首次引用顺序
state = BlockState(parent=state)                    # 注意：新 state 共享同一 env
state.tokens = [{"type": "footnotes", "children": children}]
output = md.render_state(state)
return result + output
```

`parse_footnote_item`（[`footnotes.py:63-86`](src/mistune/plugins/footnotes.py#L63-L86)）按 `key` 从 `ref_footnotes` 取定义文本，处理缩进续行后通过 `state.child_state(text + "\n")` 递归块解析（脚注内可以有段落、代码块、引用、链接引用定义等），返回：

```python
{"type": "footnote_item", "children": children,
 "attrs": {"key": key, "index": index}}
```

HTML 渲染（[`footnotes.py:109-121`](src/mistune/plugins/footnotes.py#L109-L121)）：

```python
def render_footnotes(renderer, text):
    return '<section class="footnotes">\n<ol>\n' + text + "</ol>\n</section>\n"

def render_footnote_item(renderer, text, key, index):
    i = str(index)
    back = '<a href="#fnref-' + i + '" class="footnote">&#8617;</a>'
    ...
    return '<li id="fn-' + i + '">' + text + "</li>\n"
```

渲染器分发（[`html.py:90-107`](src/mistune/renderers/html.py#L90-L107)）对带 `raw` 的 `footnote_ref` 以 `func(raw, **attrs)` 调用，对带 `children` 的 `footnote_item` 先渲染子节点再以 `func(text, key=..., index=...)` 调用。**正文引用的 index 与页尾 item 的 index 同源**（都来自 `footnote_indexes` / `enumerate(notes)`），这就是"编号分配与 HTML 渲染之间保持一致"的结构性保证。

### 2.5 共享 env 与服务端渲染隔离

`BlockState` 的 env 继承规则（[`core.py:43-67`](src/mistune/core.py#L43-L67)）：

```python
if parent:
    self.env = parent.env      # 子 state / 钩子新建 state 共享同一个 env 字典
else:
    self.env = {"ref_links": {}}
```

因此一次 `Markdown.parse` 内，块解析、主文档内联、脚注正文递归解析、页尾渲染全部读写同一个 env；而每次 `parse()` 在未传入 state 时都会新建 `BlockState()`（[`markdown.py:79-80`](src/mistune/markdown.py#L79-L80)），即每个请求一份全新 env。实测用同一个 `create_markdown(plugins=["footnotes"])` 实例连续渲染两篇不同文档：

- 请求 1 `Doc one cites [^a].` + `[^a]: Note A` → `footnotes=['A']`、`indexes={'A':0}`，输出含 `Note A`、无 `Note B`；
- 请求 2 `Doc two cites [^b].` + `[^b]: Note B` → `footnotes=['B']`、`indexes={'B':0}`（编号重新从 1 开始），输出含 `Note B`、无 `Note A`。

模块级默认实例 `mistune.html`（[`__init__.py:64`](src/mistune/__init__.py#L64)，自带 `footnotes` 插件）同样是"实例复用、状态 per-parse"，适合 SSR 长文档服务；插件注册的渲染方法与规则挂在 `Markdown`/parser/renderer 对象上，可变引用状态只存在于 `state.env`，不会跨请求泄漏。

---

## 3. 映射模型与不变量

一次渲染结束后，env 中与脚注导航有关的三张表：

| 表 | 类型 | 写入阶段/顺序 | 含义 |
|---|---|---|---|
| `ref_footnotes` | `Dict[key, text]` | 阶段一，按**定义在源文件中的出现顺序**插入；同名键第一条胜出 | 每个键的定义正文 |
| `footnotes` | `List[key]` | 阶段二/三，按**首次有效引用的文档顺序**追加，去重 | 编号顺序（页尾 `<li>` 顺序） |
| `footnote_indexes` | `Dict[key, int]` | 与 `footnotes` 同步，值为 0-based 位置 | 键 → 编号的唯一真值 |

设 `n(k) = footnote_indexes[k] + 1`，则整套导航满足以下不变量：

```text
footnote_indexes[k] == footnotes.index(k)
正文引用 token.attrs.index == n(k)
页尾 footnote_item.attrs.index == enumerate(footnotes) 的位置 + 1 == n(k)
正文正向链接：  <a href="#fn-{n(k)}">   （所有出现同一 k 都相同）
页尾项目锚点：  <li id="fn-{n(k)}">
页尾回链：      <a href="#fnref-{n(k)}">  → 期望回到该脚注的引用位置
```

典型多脚注文档（官方夹具 issue #378 用例，[`tests/fixtures/footnotes.txt:101-118`](tests/fixtures/footnotes.txt#L101-L118)）的映射：

| 文档位置 | Markdown | 归一化键 | 首次引用序 | 编号 | 正向目标 | 页尾项目 | 回链目标 |
|---|---|---|---|---|---|---|---|
| 第 1 段 | `[^foo]` | `FOO` | 0 | 1 | `#fn-1` | `<li id="fn-1">`（含对 bar 的嵌套引用） | `#fnref-1` |
| 第 2 段 | `[^bar]` | `BAR` | 1 | 2 | `#fn-2` | `<li id="fn-2">` | `#fnref-2` |
| 页尾 fn-1 内 | `[^bar]`（脚注正文内引用） | `BAR` | 已存在，复用 | 2 | `#fn-2` | — | — |

注意最后一行：`[^bar]` 在正文已被引用，所以脚注内的第二次出现直接复用编号 2，页尾 `fn-2` 存在，链接自洽。但这也使产物中出现了两个 `id="fnref-2"`（正文一个、fn-1 内一个）——重复 ID 问题在官方金标准夹具中就已存在。

---

## 4. 场景一：定义先于正文

### 4.1 实测输入

定义在源文件开头，且定义顺序（b、a）与正文引用顺序（a、b）相反：

```markdown
[^b]: Definition B (defined first in source).

[^a]: Definition A (defined second).

Body cites A [^a] first, then B [^b].
```

### 4.2 实测输出

```html
<p>Body cites A <sup class="footnote-ref" id="fnref-1"><a href="#fn-1">1</a></sup> first, then B <sup class="footnote-ref" id="fnref-2"><a href="#fn-2">2</a></sup>.</p>
<section class="footnotes">
<ol>
<li id="fn-1"><p>Definition A (defined second).<a href="#fnref-1" class="footnote">&#8617;</a></p></li>
<li id="fn-2"><p>Definition B (defined first in source).<a href="#fnref-2" class="footnote">&#8617;</a></p></li>
</ol>
</section>
```

渲染后 env 的实际状态：

```text
ref_footnotes keys: ['B', 'A']      # 定义收集顺序 = 源文件顺序
footnotes (first-ref order): ['A', 'B']
footnote_indexes: {'A': 0, 'B': 1}
ID 出现序列: ['fnref-1', 'fnref-2', 'fn-1', 'fn-2']   # 无重复
```

### 4.3 对页尾项目与回链映射的影响

- **页尾项目按引用序重排**：源文件中 `[^b]` 定义在前，但页尾第 1 项是 `fn-1` = A 的内容（`Definition A...`），第 2 项才是 B。`parse_footnote_item` 按 `enumerate(notes)` 生成项目、再用 `ref[key]` 回填文本，定义字典的插入顺序完全不参与编号。
- **回链映射随之正确**：A 的正文引用是 `fnref-1 → #fn-1`，页尾 `fn-1` 的回链是 `#fnref-1`；B 同理为 2。四条锚点两两闭合，无重复 ID。
- **定义位置的其他变体同样安全**：单条定义在引用之前（`[^1]: ...` 开头、正文 `[^1]` 在后）实测输出编号 1、映射闭合；定义分散在段落之间、定义在文末（最常见写法）也由同一机制覆盖。
- **同名重复定义**：`[^x]: FIRST` 与后文 `[^x]: SECOND` 同时存在时，`parse_ref_footnote` 的 `if key not in ref` 保证第一条生效，页尾渲染 `FIRST definition.`（实测）。

结论：定义先于正文只改变 `ref_footnotes` 的插入顺序，不改变编号、页尾顺序或回链映射；这是"收集"与"编号"两个阶段解耦的直接收益。

---

## 5. 场景二：同一脚注多次引用

### 5.1 实测输入与输出

```markdown
First cite [^x] here.

Second cite [^x] there.

Third cite [^x] everywhere.

[^x]: The one shared definition.
```

```html
<p>First cite <sup class="footnote-ref" id="fnref-1"><a href="#fn-1">1</a></sup> here.</p>
<p>Second cite <sup class="footnote-ref" id="fnref-1"><a href="#fn-1">1</a></sup> there.</p>
<p>Third cite <sup class="footnote-ref" id="fnref-1"><a href="#fn-1">1</a></sup> everywhere.</p>
<section class="footnotes">
<ol>
<li id="fn-1"><p>The one shared definition.<a href="#fnref-1" class="footnote">&#8617;</a></p></li>
</ol>
</section>
```

```text
footnotes: ['X']   footnote_indexes: {'X': 0}
ID 出现序列: ['fnref-1', 'fnref-1', 'fnref-1', 'fn-1']
DUPLICATE IDS: ['fnref-1']
```

token 级序列（另一个 X/Y 交错用例）也证实复用关系：

```text
footnote_ref raw=X attrs={'index': 1}
footnote_ref raw=Y attrs={'index': 2}
footnote_ref raw=X attrs={'index': 1}   # 重复键不改编号
footnote_ref raw=Y attrs={'index': 2}
footnote_ref raw=X attrs={'index': 1}
```

### 5.2 出现位置级映射表（当前实现）

| 引用出现 | 所在段落 | 渲染元素 id | 正向 href | 可见编号 |
|---|---|---|---|---|
| X 第 1 处 | 第 1 段 | `fnref-1`（与后两处重复） | `#fn-1` | 1 |
| X 第 2 处 | 第 2 段 | `fnref-1`（重复） | `#fn-1` | 1 |
| X 第 3 处 | 第 3 段 | `fnref-1`（重复） | `#fn-1` | 1 |
| 页尾 X | `<li>` | `fn-1`（唯一） | — | 回链 `#fnref-1` |

### 5.3 回链实际落到哪里

用 Python `html.parser` 按树序收集带 id 的元素和回链锚点（模拟浏览器片段解析与 `document.getElementById` 的"返回第一个匹配"语义）：

```text
elements with id, in tree order:
  ('fnref-1', 'sup', (1, 6))    # 第一处引用的 <sup>
  ('fnref-1', 'sup', (1, 76))   # 第二处
  ('fnref-1', 'sup', (1, 146))  # 第三处
  ('fn-1', 'li', (4, 0))
backlink target: fnref-1 -> browser resolves to first id: ('fnref-1', 'sup', (1, 6))
```

即页尾唯一的 ↩ 链接 `href="#fnref-1"` 只会把读者带回**第一处**引用；第二、第三处引用在 DOM 中没有任何唯一 id，既不能被回链精确寻址，也不能被外部链接、`#fnref-1` 之外的深链、CSS `:target`/`scroll-margin` 或无障碍导航区分。重复 id 本身也违反 HTML 规范对 id 唯一性的要求。

### 5.4 映射基数视角

- **正向（正文 → 页尾）是 n:1**：任意多处引用同一键都收敛到同一个 `fn-{n}`，这正是脚注编号应有的语义，当前实现完全正确。
- **反向（页尾 → 正文）当前是 1:1**：一个 `fn-{n}` 只生成一个 `#fnref-{n}`，而该锚点在多引用时名义上对应 n 个位置、实际解析到第 1 个。完整的页面导航要求反向是 **1:n**：页尾应为每个引用位置提供一个可独立寻址的返回目标。

需要客观说明：单回链到首个引用是 PHP Markdown Extra 风格脚注的传统行为，也是本插件 docstring（[`footnotes.py:125-147`](src/mistune/plugins/footnotes.py#L125-L147)）与全部现有夹具/测试所固化的预期；因此这不是解析崩溃，而是"多次引用"这一输入形态下导航粒度不足。题目要求的"每个引用位置可返回"恰好指向这一缺口。

---

## 6. 场景三：未使用定义（及无定义引用）

### 6.1 实测：未使用定义不产生页尾项目

```markdown
Only used [^used] in body.

[^used]: I am used.

[^unused1]: I am never cited.

[^unused2]: Neither am I.
```

```html
<p>Only used <sup class="footnote-ref" id="fnref-1"><a href="#fn-1">1</a></sup> in body.</p>
<section class="footnotes">
<ol>
<li id="fn-1"><p>I am used.<a href="#fnref-1" class="footnote">&#8617;</a></p></li>
</ol>
</section>
```

```text
ref_footnotes keys: ['USED', 'UNUSED1', 'UNUSED2']   # 三个定义都被收集
footnotes (first-ref order): ['USED']                # 只有被引用的键入表
footnote_indexes: {'USED': 0}
```

对页尾项目与映射的具体影响：

1. **不生成 `<li>`**：钩子遍历的是 `notes`（被引用键），不是 `ref_footnotes`（全部定义）；`UNUSED1/UNUSED2` 没有对应的 `footnote_item`。
2. **不占用编号、不产生跳号**：编号来自 `enumerate(notes)` 的位置，与定义总数无关。上例中 `USED` 即使面对两个未使用定义仍编号为 1。
3. **不产生回链、不进入锚点映射**：没有 item 就没有 `fn-n`，自然也没有回链。
4. **定义文本不会被渲染泄漏**：未使用定义的原文只作为字符串存在 `ref_footnotes` 中，`parse_footnote_item` 不会对它调用；块正则消费了该定义块，它也不会作为正文段落出现。
5. **对其他键零干扰**：未使用定义不修改 `footnotes`/`footnote_indexes`，因此其他键的编号与回链映射不受影响。

### 6.2 对称边界：有引用语法但无定义

当 `[^one]` 在 `ref_footnotes` 中查不到键时，`parse_inline_footnote` 走 else 分支输出 `{"type": "text", "raw": "[^one]"}`（[`footnotes.py:46-47`](src/mistune/plugins/footnotes.py#L46-L47)）。官方夹具第一个用例（[`footnotes.txt:3-7`](tests/fixtures/footnotes.txt#L3-L7)）固化了这一行为：

```markdown
none [^1]
```
→ `<p>none [^1]</p>`（没有 `<sup>`、没有 `<section>`）。

所以"进入脚注编号体系"的充要条件是：**内联引用在渲染阶段命中且 `ref_footnotes` 中存在同归一化键的定义**。未使用定义是"收集了但未进入引用状态"，无定义引用是"出现了但未通过准入"，两者都不参与编号与页尾映射。

---

## 7. 引用顺序变化的对照实验

保持三个定义及其源顺序完全不变（`[^c]`、`[^b]`、`[^a]`），只改变正文引用次序：

**P1 — 引用顺序 a → b → c：**

```markdown
[^c]: C def.
[^b]: B def.
[^a]: A def.

a [^a] b [^b] c [^c]
```
```text
ref_footnotes keys: ['C', 'B', 'A']
footnotes: ['A', 'B', 'C']
footnote_indexes: {'A': 0, 'B': 1, 'C': 2}
正文编号/锚点: A→fnref-1/#fn-1  B→fnref-2/#fn-2  C→fnref-3/#fn-3
页尾 <li> 顺序: fn-1=A def. / fn-2=B def. / fn-3=C def.
```

**P2 — 引用顺序 c → b → a：**

```markdown
[^c]: C def.
[^b]: B def.
[^a]: A def.

c [^c] b [^b] a [^a]
```
```text
ref_footnotes keys: ['C', 'B', 'A']      # 定义收集顺序两次完全相同
footnotes: ['C', 'B', 'A']              # 编号顺序随引用序翻转
footnote_indexes: {'C': 0, 'B': 1, 'A': 2}
正文编号/锚点: C→fnref-1/#fn-1  B→fnref-2/#fn-2  A→fnref-3/#fn-3
页尾 <li> 顺序: fn-1=C def. / fn-2=B def. / fn-3=A def.
```

### 7.1 实验说明的规律

- 编号函数是 `n(k) = 1 + k 在"首次有效引用序列"中的位置`，**输入是引用顺序，不是定义顺序，也不是键的字典序**。引用顺序变化时编号必然相应变化——这与学术排版中"脚注按正文出现顺序编号"的语义一致。
- 但在**每一次渲染内部**，无论顺序如何置换，三张表与两类 token 始终闭合：P1/P2 中每个正文 `href="#fn-n"` 都有同号 `<li id="fn-n">`，每个页尾回链 `#fnref-n` 都与正文 `<sup id="fnref-n">` 同号。一致性由"单一 `footnote_indexes` 真值 + env 全链路共享 + 钩子在主渲染后构建页尾"保证，而不是靠约定或事后修补。
- 因此"编号稳定"需要区分两个层面：
  - **文档内稳定（当前已保证）**：同一次渲染中，同一键的所有出现编号相同；编号在编号分配与 HTML 渲染之间不漂移。
  - **跨编辑/跨渲染稳定（当前不保证，也是顺序编号制的本质）**：重排引用、在前面插入新引用都会让后续键的号码平移（例如在 P1 的 `a` 之前插入一个新脚注 `z`，则 A 从 1 变 2、B 从 2 变 3……）。若长文档场景要求号码跨版本固定（例如按键名或定义顺序编号），需要把编号分配改为渲染前的独立确定性映射（先全文扫描引用集合，再分配，再渲染），但这会同时改变页尾排列语义，属于产品决策而非缺陷修复。

---

## 8. 目标方案：编号层不变，新增"引用出现层"

题目的核心要求是"引用顺序变化时**同时**保持编号稳定和每个引用位置可返回"。对现有架构侵入最小、且不破坏既有编号语义的方案，是把当前合并在 `fnref-{n}` 一个 id 里的两个职责拆开：

- **编号层（note 粒度）**：维持 `key → n` 的首次引用序映射（`footnotes` / `footnote_indexes`），继续决定可见数字、`#fn-{n}` 正向链接和页尾 `<li id="fn-{n}">`。引用顺序变化时的编号行为与现状完全一致，端到端一致性不变。
- **出现层（occurrence 粒度，新增）**：每次内联引用分配一个文档内唯一的出现序号 `j`（每键从 1 递增），生成唯一锚点 `fnref-{n}-{j}`，并在 env 中按文档顺序记录 `key → [anchor_id, ...]`；页尾 `footnote_item` 渲染与该键出现次数相同的回链，每个回链精确指向一个出现锚点。

### 8.1 需要的状态与改动点

在 `state.env` 中新增（均为 per-parse，SSR 安全）：

```python
"footnote_occ_count": Dict[str, int],       # key -> 已分配出现次数
"footnote_occurrences": Dict[str, List[str]] # key -> [f"fnref-{n}-{j}", ...]（文档顺序）
```

改动集中在 [`footnotes.py`](src/mistune/plugins/footnotes.py) 的四个函数：

1. `parse_inline_footnote`（L30-48）：在现有编号逻辑之后追加出现计数与锚点登记，token attrs 增加 `ref_id`、`occ`：

   ```python
   occ_counts = state.env.setdefault("footnote_occ_count", {})
   occ_counts[key] = occ_counts.get(key, 0) + 1
   j = occ_counts[key]
   ref_id = f"fnref-{indexes[key] + 1}-{j}"
   state.env.setdefault("footnote_occurrences", {}).setdefault(key, []).append(ref_id)
   state.append_token({"type": "footnote_ref", "raw": key,
                      "attrs": {"index": indexes[key] + 1,
                                "ref_id": ref_id, "occ": j}})
   ```

2. `render_footnote_ref`（L103-106）：`id` 改用 `ref_id`（`href` 仍为 `#fn-{index}`，可见数字仍为 `index`）：

   ```python
   def render_footnote_ref(renderer, key, index, ref_id, occ):
       i = str(index)
       return (f'<sup class="footnote-ref" id="{ref_id}">'
               f'<a href="#fn-{i}">{i}</a></sup>')
   ```

3. `md_footnotes_hook`（L96）：把出现锚点列表挂到 item attrs：

   ```python
   occs = state.env.get("footnote_occurrences", {})
   children = []
   for i, k in enumerate(notes):
       item = parse_footnote_item(md.block, k, i + 1, state)
       item["attrs"]["occ_refs"] = list(occs.get(k, []))
       children.append(item)
   ```

4. `render_footnote_item`（L113-121）：把单个回链展开为每个出现一个回链（可带 `aria-label`/`title`）：

   ```python
   def render_footnote_item(renderer, text, key, index, occ_refs):
       i = str(index)
       backs = " ".join(
           f'<a href="#{rid}" class="footnote" '
           f'aria-label="返回第{j}处引用">&#8617;{j}</a>'
           for j, rid in enumerate(occ_refs, 1)
       )
       text = text.rstrip()
       if text.endswith("</p>"):
           text = text[:-4] + " " + backs + "</p>"
       else:
           text = text + "\n" + backs
       return f'<li id="fn-{i}">{text}</li>\n'
   ```

   兼容性可选：保留首个出现的 `id="fnref-{n}"`（或将 `fnref-{n}` 作为第一个锚点的别名），使旧的外部深链与既有 CSS 选择器不失效；新增的 `fnref-{n}-{j}` 承担精确回返。

### 8.2 目标映射（三次引用同一脚注）

| 引用出现 | 唯一锚点 id | 正向链接 | 页尾回链 |
|---|---|---|---|
| X 第 1 处 | `fnref-1-1` | `#fn-1`（数字 1 不变） | `↩1 → #fnref-1-1` |
| X 第 2 处 | `fnref-1-2` | `#fn-1` | `↩2 → #fnref-1-2` |
| X 第 3 处 | `fnref-1-3` | `#fn-1` | `↩3 → #fnref-1-3` |

编号 `1` 由 `I['X']=0` 决定，与现状逐字节一致；变化的只是回链基数从 1 变 n、引用锚点从重复 id 变唯一 id。引用顺序置换时，`n(k)` 仍按第 7 节的规则随首次引用序变化（编号稳定地"跟随同一规则"），而每个出现的 `j` 按其在文档中的发生顺序分配，任何顺序下回链都能精确回到对应位置。

### 8.3 原型实测验证

为确认上述方案可行，在仓库外 `/tmp/mistune-probe/prototype_occ.py` 写了一个原型插件：复用官方 `REF_FOOTNOTE` 块规则、`parse_ref_footnote`、`parse_footnote_item` 与 `render_footnotes`，仅替换内联引用解析、页尾钩子和两个渲染函数（**未修改项目源码**）。实测结果：

- **同一键引用 3 次**：生成 `id="fnref-1-1"`、`fnref-1-2`、`fnref-1-3` 三个唯一锚点；页尾 `fn-1` 内渲染 3 个回链；程序化校验 `all(back_target in ids)` 与 `all(forward_target in ids)` 均为 `True`，全部 id 唯一。
- **定义先于正文 + 同键两次**（`[^b]`/`[^a]` 定义在前，正文 A、B、再 A）：

  ```html
  <p>A <sup class="footnote-ref" id="fnref-1-1"><a href="#fn-1">1</a></sup>
     then B <sup class="footnote-ref" id="fnref-2-1"><a href="#fn-2">2</a></sup>;
     again A <sup class="footnote-ref" id="fnref-1-2"><a href="#fn-1">1</a></sup>.</p>
  ...
  <li id="fn-1"><p>A def second. <a href="#fnref-1-1" ...>↩1</a> <a href="#fnref-1-2" ...>↩2</a></p></li>
  <li id="fn-2"><p>B def first. <a href="#fnref-2-1" ...>↩1</a></p></li>
  ```

  键 A 的编号稳定为 1（两处出现共享 `fn-1`），两个出现各有独立回链；定义顺序（B、A）不影响页尾顺序（A、B）。
- **未使用定义**：`[^dead]` 不产生任何项目或锚点，`USED` 仍为编号 1、单回链闭合。
- **顺序置换 P2（c,b,a）**：C=1/B=2/A=3，occurrence 锚点 `fnref-1-1/2-1/3-1` 与页尾三个回链一一对应，全部目标可解析。

这证明"编号稳定"与"每位置可返回"可以在同一套 env 状态上同时实现，且不需要改变现有编号分配规则。

### 8.4 必须同时闭合的时序窗口：脚注内嵌套引用

实测发现当前架构还有一个与"状态在编号分配与渲染间一致"直接相关的边界。输入：

```markdown
Body cites outer [^outer].

[^outer]: Outer text points to inner [^inner].

[^inner]: Inner note never cited in body.
```

实测输出（精简）：

```html
<p>Body cites outer <sup class="footnote-ref" id="fnref-1"><a href="#fn-1">1</a></sup>.</p>
<section class="footnotes">
<ol>
<li id="fn-1"><p>Outer text points to inner
  <sup class="footnote-ref" id="fnref-2"><a href="#fn-2">2</a></sup>.
  <a href="#fnref-1" class="footnote">&#8617;</a></p></li>
</ol>
</section>
```

`ID 出现序列: ['fnref-1', 'fn-1', 'fnref-2']` —— **存在 `#fn-2` 的正向链接，却没有 `id="fn-2"` 的页尾项目**（悬空锚点）。机理是：

1. 主文档内联渲染只遇到正文的 `[^outer]`，钩子运行时 `notes=['OUTER']`；
2. 钩子的列表推导（[`footnotes.py:96`](src/mistune/plugins/footnotes.py#L96)）据此**一次性**构建只含 outer 的 `children`；
3. 随后 `md.render_state(new_state)` 渲染页尾，`_iter_render` 才对内联于 outer 注文的 `[^inner]` 执行 `parse_inline_footnote`，此时把 `INNER` 追加进 `footnotes` 并分配 index 2；
4. 但 `footnote_item` 列表已经固定，inner 永远不会获得 `<li id="fn-2">`。

官方 #378 夹具之所以自洽，是因为 `[^bar]` 同时在正文第 2 段被引用，钩子快照里已包含 `BAR`。若采用 8.1 的 occurrence 方案，这个窗口同样会影响"脚注内引用的出现登记与回链"。三种闭合策略（按推荐度）：

- **预扫描收集（推荐用于 SSR 长文档）**：在阶段二之前/之中先对正文与所有脚注定义文本做一次引用扫描（或先递归解析所有脚注正文的内联引用），使 `footnotes`/`footnote_indexes`/`footnote_occurrences` 在构建页尾前达到最终态；编号分配与出现登记都基于完整引用集合，再执行现有渲染。
- **两趟页尾构建**：钩子先渲染一次脚注正文以发现全部嵌套键，若 `footnotes` 增长则重建 `children` 再正式渲染（需要防止重复渲染副作用）。
- **明确语义限制**：文档约定"脚注内引用的脚注也必须在正文出现"，并在文档/测试中固化；当前夹具事实上依赖这一隐含条件。

### 8.5 SSR 与工程注意事项

- 所有新增映射必须放在 `state.env`（每请求新建），不要存到 `Markdown` 实例或模块级全局；仓库 changelog 已记录对全局便利解析缓存的约束（[`docs/changes.rst:53`](docs/changes.rst#L53)，"Bound the global convenience-parser cache…"），长文档服务应继续复用 `Markdown` 实例但保持状态 per-parse。
- 锚点 id 只含 `[A-Za-z0-9_-]` 与数字，满足 [`HTMLRenderer.render_attrs`](src/mistune/renderers/html.py#L62-L70) 的属性名/属性值校验与 HTML id 字符约定；键本身经 `unikey` 后可能含空格?——不会，`unikey` 折叠空格但标签正则禁止空白，能进入解析的键不含空白（转义形式除外），但拼接锚点时仍建议对键做安全化或直接只用数字编号 + 出现序号。
- 若服务端还输出 AST/Markdown/RST 渲染器，注意脚注的三个渲染方法仅在 `md.renderer.NAME == "html"` 时注册（[`footnotes.py:163`](src/mistune/plugins/footnotes.py#L163)）；AST 路径（`renderer=None`）返回 token 树，`attrs` 中新增字段会自然随 token 暴露给消费方。
- 样式侧可配合 `section.footnotes li { scroll-margin-top: ... }`、`sup.footnote-ref:target` 等；唯一锚点后 `:target`、屏幕阅读器跳转与浏览器"返回"行为都可按出现位置精确工作。

---

## 9. 复现方式与测试基线

所有探针脚本写在仓库外的临时目录 `/tmp/mistune-probe/`（`probe_footnotes.py`、`probe2_state.py`、`prototype_occ.py`），未向项目写入任何脚本或改动源码。最小复现可直接运行：

```bash
cd /srv/fb2/morning2011/0211-mistune-2-d5ce50a7
PYTHONPATH=src python3 - <<'PY'
from mistune import create_markdown
md = create_markdown(escape=False, plugins=["footnotes"])

# 场景二：同一脚注三次引用
print(md("R1 [^x] R2 [^x] R3 [^x]\n\n[^x]: shared note.\n"))

# 场景一：定义先于正文且顺序相反
print(md("[^b]: B first.\n\n[^a]: A second.\n\nA [^a] then B [^b].\n"))

# 场景三：未使用定义
print(md("Used [^used].\n\n[^used]: yes.\n\n[^dead]: unused.\n"))
PY
```

测试基线：

```bash
python3 -m pytest -q
# 1327 passed in 4.63s

python3 -m pytest tests/test_security_footnotes.py tests/test_plugins.py -k "footnote or Footnote" -q
# 21 passed
```

与本分析直接相关的既有测试/夹具：

- [`tests/fixtures/footnotes.txt`](tests/fixtures/footnotes.txt)：8 组金标准用例，覆盖无定义字面量、单行/多行脚注、续行缩进、代码块、脚注内交叉引用（#378）、脚注内链接引用定义（#428）、列表/引用嵌套。
- [`tests/test_plugins.py:69-98`](tests/test_plugins.py#L69-L98) `TestFootnoteReferenceDefinitions`：脚注内多段落与缩进链接引用定义的保留、外层定义优先、缺失引用保持字面。
- [`tests/test_security_footnotes.py`](tests/test_security_footnotes.py)：强制脚注成员判定使用 `footnote_indexes` 映射，保护 `footnotes` 与索引表的一致性。

---

## 10. 结论

Mistune 当前的脚注导航在**编号一致性**上是严密的：块解析阶段完整收集 `ref_footnotes`，内联渲染阶段以"首次有效引用顺序"建立 `footnotes` 与 `footnote_indexes` 两张同步表，正文引用 token 的编号与页尾 `<li>` 的编号、以及两侧锚点 `fn-{n}` / `fnref-{n}` 全部从同一映射推导，并通过 `BlockState` 共享 env 贯穿编号分配与 HTML 渲染；定义先于正文、定义顺序与引用顺序相反、存在未使用定义，都只影响定义表的内容而不扰乱编号与页尾映射。

但在**回链的位置粒度**上存在明确边界：同一脚注多次引用时，所有引用位置共享重复的 `id="fnref-{n}"`，页尾只有一个回链，浏览器片段解析将其固定解析到第一处引用，因此第 2 处及以后的引用位置不可独立返回；脚注正文内引用仅存在于脚注中的键时，还会因页尾列表先于嵌套内联解析构建而产生悬空 `#fn-{n}`。

要满足"引用顺序变化时同时保持编号稳定和每个引用位置可返回"，无需改变现有编号规则：保留 `key → n` 的首次引用序映射作为编号唯一真值，在其上增加 occurrence 级唯一锚点 `fnref-{n}-{j}` 与 `key → 锚点列表` 状态，让页尾按出现次数生成一一对应的回链，并在构建页尾前闭合脚注内嵌套引用的收集时序。第 8 节的原型已实测证明该方案在定义前置、多次引用、未使用定义和引用顺序置换下均能保持编号稳定且所有导航锚点双向可解析，且状态完全 per-parse，可安全用于服务端渲染长文档。
