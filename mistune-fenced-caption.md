# Fenced `figure` 指令：参数解析内容树与最终 HTML 的一致性分析

本文分析 mistune 中 fenced 风格的 `figure` 指令在两种输入路径——**仅图片**（无指令正文）与**带标题/正文**（含图注 caption 与嵌套正文 legend）——下，参数解析产生的 token 内容树如何在最终 HTML 结构中保持一致，以及图注、嵌套文本和图片内容三者之间如何避免互相吞并。

涉及的核心源码：

- `src/mistune/directives/_fenced.py`：fenced 指令的传输层（围栏识别、三段切分）
- `src/mistune/directives/_base.py`：指令基类（选项解析、子状态递归解析）
- `src/mistune/directives/image.py`：`Figure` 插件与四个渲染函数
- `src/mistune/markdown.py`：block token → inline token 的统一后处理
- `src/mistune/renderers/html.py`：按 token `type` 分派渲染

---

## 1. 两条路径的共同入口与分叉点

### 1.1 传输层：围栏正则先把源文切成三段（两条路径共用）

`FencedDirective._process_directive`（`_fenced.py:106`）先按配对的结束围栏截取指令体 `text`，再用模块级正则 `_directive_re`（`_fenced.py:16-20`）一次性切出三个**具名捕获组**：

```
{type} title\n
:option: value\n      ← options（选项段）
\n
content text          ← text（正文段）
```

| 捕获组 | 含义 | 后续消费者 |
|---|---|---|
| `title` | 图片 URL，`parse_title(m)` 读取 | 始终进入 `block_image.attrs.src` |
| `options` | `:key: value` 选项行，`parse_options(m)` 解析 | `_parse_attrs` → 图片属性 / figure 属性 |
| `text` | 围栏内剩余正文，`parse_content(m)` 读取 | 仅 `Figure.parse_directive_content` 使用 |

这一正则是第一道**结构隔离**：title/options 在标题行与选项段被消费，content 被限制在选项段之后的独立捕获组里，正文文本在物理上不可能反向"吞掉" URL 或选项。

### 1.2 分叉点：`Figure.parse` 中的正文判定

`Figure.parse`（`image.py:116-139`）对两条路径执行**同一套骨架**，只在最后一步条件性扩展：

```python
children = [{"type": "block_image", "attrs": image_attrs}]   # ① 图片永远是第一个孩子
content = self.parse_directive_content(block, m, state)       # ② 正文解析（可能返回 None）
if content:
    children.extend(content)                                  # ③ 有正文才追加 caption/legend
return {"type": "figure", "attrs": fig_attrs, "children": children}
```

- **路径 A（仅图片）**：围栏内没有正文，`parse_content(m)` 得到空串，`parse_directive_content` 在 `image.py:103-104` 提前 `return None`。`children` 只有一个 `block_image`。
- **路径 B（带标题/正文）**：正文非空，经过独立的子状态解析后产出 `figcaption`（必有）和 `legend`（可选），按固定顺序 `extend` 到图片之后。

两条路径产出的**根节点类型恒为 `figure`、第一个孩子恒为 `block_image`**，差异只体现在孩子列表尾部是否追加节点。渲染端因此无需区分输入路径，只需按 token 类型逐个渲染孩子。

---

## 2. 责任边界：三层各司其职

| 层 | 代表函数 | 职责 | 明确**不负责**的事 |
|---|---|---|---|
| 传输层 | `FencedDirective` / `FencedParser` | 围栏配对、切出 title/options/text 三个字符串 | 不理解 figure 语义，不创建任何 figure token |
| 指令插件层 | `Figure.parse` / `parse_directive_content` | 选项→属性的映射与校验、构造 `figure`/`block_image`/`figcaption`/`legend` token 树 | 不直接产出 HTML 字符串；不解析行内语法 |
| 渲染层 | `render_figure` / `render_block_image` / `render_figcaption` / `render_legend` | 每个 token 类型对应一个独立 HTML 标签 | 不感知内容来自哪条路径，不跨节点拼接 |

边界的关键约束：

1. **选项分流在插件层完成，图片与 figure 的属性互不可见。** `Figure.parse` 先用 `_parse_attrs`（`image.py:19-37`）把 `alt/width/height/target` 收进 `image_attrs`，再把 `align` 从图片属性中 `pop` 出来转交给 `fig_attrs`（`image.py:121-124`），`figwidth/figclass` 也只写入 `fig_attrs`。于是图片尺寸样式不可能污染外层 `<figure>` 标签，`figwidth` 也不可能泄漏到 `<img>`。
2. **渲染函数只接收自己的参数。** `render_figure(self, text, align, figwidth, figclass)` 的 `text` 是框架渲染完所有孩子后拼好的字符串（`html.py:97-107` 的 `render_token` 递归机制），figure 渲染函数本身不拆解孩子，因此无法把图注并入图片或反之。
3. **RST 与 fenced 共享同一插件逻辑。** `RSTParser` 与 `FencedParser` 只在 `parse_content` 的缩进剥离方式上不同（`_rst.py:33-36` vs `_fenced.py:35-36`）；一旦得到正文文本，`Figure` 的处理代码完全相同，两条语法风格的责任边界一致。

---

## 3. 路径 B 的内容树：caption 与 legend 的切分规则

`parse_directive_content`（`image.py:99-114`）把正文交给**独立子状态**解析，再按 token 位置切分：

```python
content = self.parse_content(m)
if not content:
    return None
tokens = list(self.parse_tokens(block, content, state))   # 子状态 block 解析
caption = tokens[0]
if caption["type"] == "paragraph":
    caption["type"] = "figcaption"                        # 首段原地改类型
    children = [caption]
    if len(tokens) > 1:
        children.append({"type": "legend", "children": tokens[1:]})
    return children
return None
```

### 3.1 子状态隔离：嵌套正文无法吞并外层

`DirectiveParser.parse_tokens`（`_base.py:29-38`）调用 `state.child_state(text)` 创建**全新的 `BlockState`**（`core.py:62-67`），在其中运行完整 block 解析。子状态：

- 拥有独立的 `tokens` 列表，解析结果只能通过返回值回到父树，不能直接 `append` 到 figure 之外；
- 共享父状态的 `env`（引用定义等），但游标 `cursor/cursor_max` 独立，正文解析不会移动外层围栏的消费位置；
- 受 `max_nested_level` 保护：达到嵌套深度上限时会从规则表中移除指令规则自身（`_base.py:31-34`），深层嵌套退化为普通代码块，杜绝递归吞并。

### 3.2 位置即身份：第一个 paragraph 才是 caption

切分只看**位置与类型**两个条件，不依赖任何字符串标记：

| 正文形态 | `tokens[0]` 类型 | 结果 |
|---|---|---|
| 单个段落 | `paragraph` | 1 个 `figcaption`，无 legend |
| 段落 + 空行 + 其他块（引用/列表/多段） | `paragraph` | `figcaption` + `legend`（含其余全部 token） |
| 首个块不是段落（如 `> quote` 开头） | `block_quote` 等 | 整体 `return None`，**正文被丢弃**，退化为路径 A |

最后一行是一种 **fail-closed（失败闭合）** 策略：无法明确判定图注边界时，宁可不渲染正文，也不允许非段落内容冒用 `figcaption` 标签或吞并图片位。该行为有 fixture 锁定（`tests/fixtures/fenced_figure.txt:129-137`）。

### 3.3 行内语法的延迟解析：caption 文本不在 block 阶段被吞

被改类型的 caption token 保留的是 `"text"` 字段（原文串），而不是现成的孩子节点。统一后处理 `Markdown._iter_render`（`markdown.py:59-69`）在渲染前遍历整棵树：

```python
elif "text" in tok:
    text = tok.pop("text")
    tok["children"] = self.inline(text.strip(" \r\n\t\f"), state.env)
```

即 caption 里的 `**emphasis`` 直到渲染前才由 inline parser 展开为 `<strong>`。这保证：

- block 阶段的 `paragraph → figcaption` 改类型操作不会破坏行内文本；
- 行内解析作用于 caption 这一个 token 的文本，输出挂到该 token 自己的 `children` 下，不会溢出到 legend 或图片。

---

## 4. 内容树到 HTML 的一一对应

实测两种路径产出的 token 树与 HTML（通过 `BlockState` 导出验证）：

**路径 A — 仅图片：**

```json
[{"type": "figure", "attrs": {}, "children": [
  {"type": "block_image", "attrs": {"src": "picture.png"}}
]}]
```
```html
<figure class="figure">
<div class="block-image"><img src="picture.png" /></div>
</figure>
```

**路径 B — 图注 + 嵌套正文：**

```json
[{"type": "figure", "attrs": {}, "children": [
  {"type": "block_image", "attrs": {"src": "picture.png"}},
  {"type": "figcaption", "text": "a caption with **emphasis** text\n"},
  {"type": "legend", "children": [
    {"type": "blank_line"},
    {"type": "block_quote", "children": [
      {"type": "paragraph", "text": "quote\n"}]}
  ]}
]}]
```
```html
<figure class="figure">
<div class="block-image"><img src="picture.png" /></div>
<figcaption>a caption with <strong>emphasis</strong> text</figcaption>
<div class="legend">
<blockquote><p>quote</p></blockquote>
</div>
</figure>
```

对应关系是严格的**同构映射**：

| token | 渲染函数 | HTML 外壳 |
|---|---|---|
| `figure` | `render_figure` (`image.py:152`) | `<figure class="figure" …>…</figure>` |
| `block_image` | `render_block_image` (`image.py:56`) | `<div class="block-image"><img/></div>` 或 `<a class="block-image">…</a>` |
| `figcaption` | `render_figcaption` (`image.py:171`) | `<figcaption>…</figcaption>` |
| `legend` | `render_legend` (`image.py:175`) | `<div class="legend">…</div>` |

`render_token`（`html.py:90-107`）按 `token["type"]` 取方法、按 `children`/`text`/`attrs` 的存在与否决定调用形状，每个 token 独立闭合自己的标签，不存在跨 token 的标签借用。

---

## 5. 三者互不吞并的防线汇总

针对"图片内容、图注、嵌套文本互相吞并"这一问题，代码建立了五道独立防线：

1. **正则分组隔离（输入侧）**
   `_directive_re` 的 `title/options/text` 三个具名组互斥匹配；URL 与选项在正文段开始前就被消费完毕，正文永远无法回写 `src` 或选项。

2. **固定槽位 + 追加构造（树结构侧）**
   `children` 以 `block_image` 初始化，caption/legend 只能 `extend` 到尾部（`image.py:131-134`）。图片的第一个孩子位置是硬编码的，任何正文解析结果都不能替换或前置它，因此图注不可能吞并图片。

3. **子状态沙箱（递归解析侧）**
   正文在 `child_state` 中独立解析（`_base.py:36`），嵌套块（引用、列表、嵌套指令）被关在 `legend.children` 子树内，既不能逃逸到 figure 外，也不能上移取代 caption；深度超限自动禁用指令规则（`_base.py:31-34`）。

4. **首段类型门控（caption 边界侧）**
   仅 `tokens[0]` 为 `paragraph` 时才生成 `figcaption`，其余 token 整体落入 `legend`；首块非段落则整体放弃（`image.py:107-114`）。caption 与 legend 的边界由位置唯一确定，legend 中的段落再多也不会被提升为图注。

5. **按类型分派的独立渲染函数（输出侧）**
   四类 token 各有注册的渲染函数（`image.py:146-149`），各自输出独立闭合的 HTML 元素；figure 渲染函数只包外壳、不解析孩子，渲染期同样没有吞并通道。属性再经 `render_attrs`/`sanitize_url` 转义（`html.py:62-88`），内容也无法借属性值突破标签边界。

### 值得注意的两个边界行为

- **正文被静默丢弃无诊断**：首块非段落时 `parse_directive_content` 返回 `None`，figure 仍正常渲染但正文消失，且没有 `block_error` 提示。这是当前的既定行为（fixture 已锁定），属于"安全但静默"的权衡。
- **`caption["type"]` 为原地修改**（`image.py:109`）：修改的是本次子状态新产出的 token，子状态随调用结束而废弃，不存在共享引用泄漏；但如果未来复用 `parse_tokens` 的缓存结果，此处需要改为拷贝后再改类型。

---

## 6. 结论

两条路径的一致性并非靠渲染端分支判断维持，而是靠**构造期的统一骨架**保证：根节点 `figure` 与首位 `block_image` 在任何输入下都存在，路径 B 只是在尾部按"首段 paragraph → figcaption，其余 → legend，首块非段落 → 全部丢弃"的确定性规则追加节点。配合传输层正则分组、子状态沙箱、行内延迟解析和按类型独立渲染，图片、图注、嵌套正文三者分别占据互不重叠的 token 槽位与 HTML 元素，参数解析阶段的内容树与最终 HTML 结构保持严格同构。现有行为由 `tests/fixtures/fenced_figure.txt` 的 9 组用例及 `tests/test_directives.py`（68 项全通过）锁定。
