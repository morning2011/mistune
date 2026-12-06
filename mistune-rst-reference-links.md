# mistune → RST 转换中链接节点与特殊字符目标的可追踪性分析

> 分析对象：`src/mistune/renderers/rst.py`（`RSTRenderer`）
> 对照实现：`src/mistune/renderers/html.py`、`src/mistune/renderers/markdown.py`
> 解析侧：`src/mistune/inline_parser.py`、`src/mistune/_inline/links.py`、`src/mistune/helpers.py`、`src/mistune/util.py`
> 下游验证：docutils 0.23.1（对生成的 RST 做实际解析，报告 system message 与 doctree 结构）
> 版本基准：当前分支 `task/235`

---

## 1. 结论速览

服务端把 Markdown 渲染成 RST 时，**所有形式的超链接最终都收敛到同一种 RST 语法**——行内嵌入式匿名引用（embedded-URI anonymous reference）：

```rst
`链接文本 <目标URL>`__
```

这一行由 `RSTRenderer.link()` 单一方法生成（`rst.py:64-67`）：

```python
def link(self, token, state):
    attrs = token["attrs"]
    text = self.render_children(token, state)
    return "`" + text + " <" + cast(str, attrs["url"]) + ">`__"
```

该方法**只读取 `attrs["url"]`，完全不读取 `attrs["title"]`，也不读取 `ref` / `label` 等引用元数据**，并且对 URL 与链接文本都不做任何 RST 侧转义。由此产生两条贯穿全文的主线：

1. **节点类型差异被抹平**：内联链接、完整/折叠/快捷引用链接、自动链接、自动邮件、裸 URL 插件在 token 阶段结构不同，但渲染后语法同构，区别仅存于“文本/目标”的取值来源；引用标签（label）和标题（title）在这一步被系统性丢弃。
2. **特殊字符目标的安全性完全依赖解析期的 `escape_url`**：渲染期不再转义。目标里的 `< > " ` \` 空格等在解析期被百分号编码而“安全”，但**链接文本里的反引号、硬换行、嵌套标记、HTML 标签等没有等价保护**，会直接破坏 RST 短语引用边界或改变下游语义。

下游（docutils）实测表明：常规 URL 与多数编码后的目标可正确还原为 `reference refuri=...`；但**空目标、含硬换行的链接、反引号位于文本边缘、代码跨接等场景会产生 ERROR/WARNING 级 system message 与 `problematic` 节点，链接目标在这些场景下实际丢失或被改写**。

---

## 2. 链接相关节点的类型差异（token 层）

Markdown 解析阶段会产生多种携带“链接目标”的节点。它们在 token 层的字段差异如下（实测 dump 得到）：

| 节点来源 | token `type` | 关键字段 | 目标 URL 来源 | title | label/ref |
|---|---|---|---|---|---|
| 内联链接 `[t](u "T")` | `link` | `attrs={url,title}` | 字面量，经 `escape_url` | 有 | 无 |
| 完整引用 `[a][r]` | `link` | `attrs={url,title}`, `ref`, `label` | `env.ref_links` 解析 | 可空 | **有** |
| 折叠引用 `[c][]` | `link` | 同上 | 同上 | 可 `None` | **有** |
| 快捷引用 `[s]` | `link` | 同上 | 同上 | 可 `None` | **有** |
| 自动链接 `<https://…>` | `link` | `attrs={url}`，外加 `_autolink` | 文本即目标 | 无 | 无 |
| 自动邮件 `<u@e.com>` | `link` | `attrs={url:"mailto:…"}`，`_autolink` | 合成 `mailto:` 前缀 | 无 | 无 |
| 裸 URL（`url` 插件） | `link` | `attrs={url}`，`_autolink` | 匹配文本 | 无 | 无 |
| 内联图片 `![alt](u "T")` | `image` | `attrs={url,title}` | 字面量 | 有 | 无 |
| 引用图片 `![p][r]` | `image` | `attrs` + `ref` + `label` | `ref_links` 解析 | 可空 | **有** |
| HTML 锚点 `<a href=…>` | `inline_html`（成对出现） | 仅 `raw` 字符串 | 锁在原始 HTML 字符串里 | — | — |
| ruby 插件链接 | `link` 包 `ruby` 子节点 | `attrs` | 字面量/引用 | 可有 | 可有 |
| 脚注引用（`footnotes` 插件） | `footnote_ref` | 脚注编号 | 页内脚注 | — | — |

要点：

- **`link` 与 `image` 是两个不同的 token 类型，渲染方法也不同**（`rst.py:64` 与 `rst.py:69`），下游 RST 表达完全不同（见 §5）。
- **三种引用链接共享同一套解析逻辑**（`_inline/links.py:123-141` 的 `_parse_reference`）。引用定义本身（`[r]: /u "T"`）在 block 层**不产生任何 block token**，只写入 `state.env["ref_links"]`；解析完成后定义即“消费完毕”，原始标签字符串只以 `label`/`ref` 字段挂在使用点 token 上。
- 自动链接/裸 URL 带 `_autolink` 私有标记；该标记主要用于“显式链接文本内保留自动链接字面量”（`links.py:101-105`），RST 渲染器不读取它。
- `inline_html` 不是链接节点，**目标 URL 没有被结构化提取**，只存在于 `raw` 文本中。
- `ruby`、`footnote_ref` 等插件 token **在 RSTRenderer 上没有对应方法**，渲染时直接抛 `AttributeError: No renderer 'ruby' / 'footnote_ref'`（实测）。这意味着含这些节点的文档在 RST 通道里是“硬失败”，而不是降级。

---

## 3. RST 链接语法与渲染器的三个结构性选择

`RSTRenderer.link()` 的输出 `` `text <url>`__ `` 涉及 RST 的三条语法规则，它们共同决定了哪些信息能被追踪：

### 3.1 匿名引用：双下划线 `__`

结尾 `__` 表示**匿名超链接引用**（anonymous hyperlink），目标以嵌入式 URI 写在反引号内部。选择匿名引用的直接后果：

- **不需要也不会产生具名 target 定义**，因此同一个 URL 在页面里重复出现 N 次也不会触发 RST 的“duplicate target”冲突。实测三条相同 URL 各自独立成 `reference`，docutils 无警告。
- 链接之间**无法通过名称相互引用或复用**；Markdown 引用链接“一处定义、多处使用、按 label 维护”的结构信息在 RST 中没有对应物。
- 链接与目标在文本流里**强耦合、相邻出现**，目标可追踪性靠“嵌入式 URI 就地保留”实现，而不是靠引用表。

### 3.2 嵌入式 URI 的定界符是尖括号 `< … >`

RST 短语引用里嵌入式 URI 的语法是 `` `text <uri>`__ ``，**URI 内部不允许再出现裸的 `<` 或 `>`**——它们会提前结束 URI 段。渲染器对此零处理，安全性完全上移到解析期：

- 所有 URL 在进入 token 前都经过 `escape_url()`（`util.py:34-41`，基于 `urllib.parse.quote`）。其 `safe` 白名单为 `:/?#@!$&()*+,;=%`，因此：
  - `<` `>` `"` 反引号、反斜杠、空白等**不在白名单 → 百分号编码**（`<`→`%3C`、`>`→`%3E`、`` ` ``→`%60`、`\\`→`%5C`、`"`→`%22`）。
  - `&`、`(`、`)`、`#`、`%`、`;`、`=` 等**保留原样**。
- 实测 `[bad](https://e.com/a>b)` → `` `bad <https://e.com/a%3Eb>`__ ``，docutils 正常解析，`refuri='https://e.com/a%3Eb'`。**编码后的目标字节被原样追踪，下游拿到的是百分号编码形式而非解码后的 `>`**——目标“可追踪但形态被改写”。
- 已编码的 `%20` 因 `%` 在白名单而**不会二次编码**（实测 `a%20b` 保持不变）。

### 3.3 链接文本与 URI 共用同一对反引号，且文本不做 RST 转义

短语引用整体用单反引号 `` ` `` 定界。渲染器对 `text` 调用的是 `render_children`，**只在普通 `text()` 节点里转义了 `|`（`rst.py:54-56`），对反引号、星号、下划线等 RST 内联标记毫无防护**。这是特殊字符问题在“文本侧”的根源（详见 §6）。

---

## 4. 目标 URL（destination）层面的保留 / 改写 / 丢失

下表中的“下游结果”均为 docutils 0.23.1 实测。

| 输入情形 | RST 输出（目标部分） | 目标信息处置 | 下游 docutils 结果 |
|---|---|---|---|
| 普通 `https` URL | `` `x <https://e.com/a>`__ `` | **保留** | `reference refuri` 正确 |
| 含 `>` / `<` 的目标 | `%3E` / `%3C` | **改写**（百分号编码，字节可追踪） | 正常，`refuri` 为编码态 |
| 含反引号 `"` `\\` 的目标 | `%60` / `%22` / `%5C` | **改写**（编码） | 正常 |
| 含 `&` `(` `)` `#` `;` `=` | 原样 | **保留** | 正常 |
| 非尖括号包裹、含空格的目标 `[sp](u/a b c)` | 链接整体解析失败，输出**原始 Markdown 文本** `[sp](https://e.com/a b c)` | **目标丢失**（节点未成立） | 普通段落，无 reference |
| 尖括号包裹、含空格 `<…a b c>` | 空格→`%20` | **改写**（编码后保留） | 正常 |
| 非 ASCII（日文等） | 全部百分号编码（`%E4%BE%8B…`） | **改写**（IDNA/字节编码） | 正常，`refuri` 为编码态 |
| 空目标 `[x]()` | `` `x <>`__ `` | **保留为空，但非法** | **ERROR：Anonymous hyperlink mismatch，节点变 `problematic`，链接失效** |
| `mailto:` / `tel:` | 原样保留 | **保留** | 正常 |
| 协议相对 `//host/a`、相对路径、`#anchor` | 原样保留 | **保留** | 正常 |
| `javascript:` / `data:text/html,…` | **原样保留，无任何协议过滤** | **保留（含危险协议）** | docutils 照常生成 `reference refuri='javascript:…'`，无警告 |
| 自动邮件 `<u@e.com>` | 目标被合成为 `mailto:u@e.com`，文本是裸邮箱 | **改写**（补 `mailto:`） | 正常 |

两点需要特别强调：

1. **RST 通道没有等价于 HTML 渲染器的 `sanitize_url` / `SAFE_PROTOCOLS` 机制**（对照 `html.py:16-31,126-130`）。`javascript:`、`data:` 等在 HTML 通道会被拦截或限制的协议，在 RST 通道原样写入并被 docutils 接受。链接目标“一字不丢”，但安全语义从“过滤后保留”退化为“无条件保留”，下游若再转 HTML 需要自行兜底。
2. **空目标 `<>`` 是少数“目标被保留却导致整条链接失效”的情形**：docutils 报 `Anonymous hyperlink mismatch: 1 references but 0 targets`，整段被标记为 `problematic`。

---

## 5. 图片节点：另一套独立的目标追踪机制

`image` 不走 `link()`，而是 `RSTRenderer.image()` + `render_referrences()`（`rst.py:42-48,69-73`），机制与普通链接完全不同：

### 5.1 内联图片 → 替换引用 + 页尾 substitution 定义

```python
def image(self, token, state):
    refs = state.env["inline_images"]
    index = len(refs)
    refs.append(token)
    return "|" + self.INLINE_IMAGE_PREFIX + str(index) + "|"
```

- 使用点只输出一个替换占位符 `|img-N|`，**真正的 URL 被移到文档末尾**的 `.. |img-N| image:: <url>` 定义里（页尾集中输出，`rst.py:39,42-48`）。
- 编号 `N` 是**整页全局递增**（`state.env["inline_images"]` 在 `__call__` 初始化，跨段落累计），因此 URL 与占位符通过“全局序号”间接绑定，而不是就地相邻。跨段落、列表内、链接内嵌图片都共享同一计数器（实测列表内图片、多图、图嵌链接均为连续 `img-0/img-1/…`）。
- 占位符替换依赖页尾定义齐全；该机制把图片目标从“行内”改造成“前向引用 + 页尾定义”，**可追踪性从局部变为全局**。

### 5.2 title 与 alt 的处置在两种图片形态下不一致

- **段落内的内联图片**：输出 substitution 定义，只写 `:alt:`（值来自渲染后的 children），**`attrs["title"]` 被完全丢弃**。
  实测 `![alt text](u.png "Img Title")` →
  ```rst
  see |img-0| here

  .. |img-0| image:: https://img.example.com/i.png
     :alt: alt text
  ```
  `Img Title` 在输出中无任何痕迹 → **title 丢失**。
- **独占一个段落的图片**：走 `paragraph()` 的 figure 分支（`rst.py:88-98`），输出 `.. figure::`，此时 **title 被写入 `:alt:`，而真正的 alt 文本被降级为 figure 的说明文字（caption）**：
  实测 `![alt](f.png "FT")` →
  ```rst
  .. figure:: https://img.example.com/f.png
     :alt: FT

     alt
  ```
  这是一次**语义改写/覆盖**：HTML 中本应独立存在的 `alt` 与 `title` 两个属性，在 RST figure 里 title 抢占了 `:alt:` 槽位，原始 alt 退化为可见 caption。docutils 实测 `image alt='FT'`，证明下游看到的替代文本已经是 title 而非原 alt。
- 引用图片同样适用上述规则，且引用 label 在解析后被丢弃，只保留解析出的 URL。
- 含空格且未用尖括号包裹的图片 URL 同样解析失败，实测会被误当成普通链接碎片，**图片目标丢失**。

---

## 6. 链接文本（label text）层面的特殊字符问题

由于 `link()` 对文本不做 RST 转义，文本中的特殊字符会直接冲击 `` `… <…>`__ `` 的短语引用结构。实测如下：

| 文本中的字符 / 结构 | RST 输出 | 下游 docutils 结果 | 信息处置 |
|---|---|---|---|
| 竖线 `a\|b` | `` `a\\|b <u>`__ ``（`text()` 转义了 `\|`） | 正常，文本还原为 `a\|b` | **保留**（唯一被转义的字符） |
| 内部反引号 `a\`b` | `` `a`b <u>`__ `` | 该例侥幸解析成功但结构脆弱 | 危险，依赖具体位置 |
| 反引号在文本**开头** `` [`x] `` | `` ``x <u>`__ `` | **WARNING：Inline literal start-string without end-string，出现 `problematic`，目标退化为 URI 自身** | **链接结构破坏** |
| 反引号在文本**结尾** `[x`]` | `` `x` <u>`__ `` | 引用提前闭合，文本仅剩 `x`，URI 段游离 | **文本/目标错位** |
| 硬换行（两空格/反斜杠换行） | 被 `paragraph()` 的 line-block 拆成多行 `| `…``，短语引用跨物理行被截断 | **WARNING：phrase reference start-string without end-string，`problematic` + 目标退化为裸 URI** | **链接结构破坏，目标语义改写** |
| 多个硬换行 | 多行 line-block，引用被拆得更碎 | 同上，且更多 `problematic` | **破坏** |
| 软换行（单换行） | `softbreak` 渲染为空格，引用保持单行 | 正常，文本 `first second` | **保留（换行被规范化为空格）** |
| 内嵌强调 `*em*` / 加粗 `**b**` | 星号原样塞进引用文本 | docutils **不识别为内联标记**，doctree 里是字面 `*em*`，无 `emphasis/strong` 子节点 | **格式信息丢失（降级为字面字符）** |
| 内嵌代码 `` `code` `` | 输出双反引号 `` `use ``code`` now <u>`__ `` | 双反引号被解析成 `title_reference`，**抢占并截断短语引用**，URI 游离 | **链接结构破坏** |
| 内嵌 HTML 标签 `a<b>c` | `inline_html` 渲染为空串（`rst.py:84-86`），文本变 `ac` | 正常成链接，但可见文本少了标签内容 | **文本信息丢失** |
| HTML 实体 `&copy;` `&#65;` | 原样保留（RST 不解析 HTML 实体） | 字面量 `&copy;`，不展开为 `©`/`A` | **实体语义丢失（保留字面）** |
| 转义字符 `\*` `\_` | 解析期 unescape 后输出字面 `*` `_` | 正常 | Markdown 转义信息被移除，输出字面符号 |
| 文本结尾下划线 `x_`、双下划线 `a__b` | 原样 | 实测 docutils 容忍（在反引号短语内） | 保留，但属边界情形 |

根因小结：**RST 短语引用的定界符（反引号）与 RST 内联标记（`*`、`` ` ``、`|`、`_`）和行结构（硬换行→line-block）相互冲突，而渲染器只处理了 `|` 一个字符**。凡是文本里出现反引号或硬换行，`` `… <…>`__ `` 的边界就可能被提前闭合或跨行截断，下游要么报警告、要么把目标错误地绑定到 URI 字面量上——这正是“链接目标信息在节点类型间不可追踪”的具体表现：同一个 `link` 节点，仅因文本字符不同，下游可能得到正确 reference、`problematic` 节点或裸 URI 文本三种完全不同的结果。

---

## 7. 内联 HTML 锚点：目标彻底丢失

`<a href="https://h.example.com">html link</a>` 被解析成两个 `inline_html` 节点夹一个文本节点，而：

```python
def inline_html(self, token, state):
    # rst does not support inline html
    return ""
```

实测输出仅为 `before html link after`——**锚点标签连同 `href` 目标整体消失，链接文本作为普通文字保留，但不再是链接**。这是所有链接场景中目标信息损失最彻底的一类：HTML 通道会经 `escape_raw` 保留原始标签（`html.py:148-149`），Markdown 通道原样回写（`markdown.py:136-137`），唯独 RST 通道静默删除。块级 HTML（`block_html`）则不同，会包成 `.. raw:: html` 指令保留（`rst.py:146-148`），但行内锚点不在此列。

---

## 8. 引用链接的 label / title 可追踪性

针对 `[a][r] … [r]: /u "T"` 这类引用链接，逐项核对信息去向：

| Markdown 信息 | token 中是否存在 | RST 输出是否保留 | 说明 |
|---|---|---|---|
| 解析后的目标 URL（`/u`） | 是（`attrs.url`） | **保留** | 内嵌为 `<…>` URI |
| 引用标签 `r` / 规范化键 `ref` | 是（`label`/`ref` 字段） | **丢失** | `link()` 不读这两个字段；RST 用匿名引用，无具名 target |
| 标题 `T`（`attrs.title`） | 是 | **丢失** | `link()` 不读 `title`；RST 行内链接无 title 槽位 |
| 引用定义本身（`[r]: …`） | 否（不入 block token，仅入 `env.ref_links`） | **丢失** | 定义在解析期即被消费，RST 不输出 reference 定义表 |
| 折叠/快捷/完整三种形态 | 是（同构 token） | **形态差异丢失** | 三者渲染结果语法完全同构，无法从 RST 反推原始形态 |
| “一处定义多处引用”的复用关系 | 隐含在共享 label 中 | **丢失** | 每个使用点各自内嵌一份 URL，匿名引用间无关联 |

对照：Markdown 渲染器（`markdown.py:83-105`）会显式回写 `[text][label]` 并保留 title，HTML 渲染器把 title 放进 `title=` 属性。**RST 是三者中唯一同时丢弃 label 与 title 的通道**，可追踪的只剩“解析后的最终 URL + 链接文本”这一对。

---

## 9. 页面链接信息总账（保留 / 改写 / 丢失）

### 9.1 保留（输出中可直接追踪）

- 所有成功解析的 `link` 节点的**最终目标 URL**，以嵌入式匿名 URI 就地保留（`link()` 唯一使用的字段）。
- 链接的**可见文本主干**（经 children 渲染），软换行被规范化为空格后保留。
- 自动邮件补出的 `mailto:` 目标、相对/协议相对/页内锚点目标。
- 图片 URL：内联图片经 `|img-N|` + 页尾 `image::` 定义间接保留；独占图片经 `figure::` 保留。
- URL 中的 `& ( ) # ; = % ~` 等白名单字符按原样保留。

### 9.2 改写（信息仍在，但形态/语义变化）

- URL 中的 `< > " ` 反引号、反斜杠、空格、非 ASCII → **百分号编码**；下游拿到的是编码态 `refuri`，需解码才能还原原始字符。
- 自动邮件文本去掉 `< >`，目标新增 `mailto:` 前缀。
- 三种引用链接 + 自动链接 + 裸 URL → **统一改写为同一种 `` `text <url>`__ `` 匿名引用**，节点类型差异被抹平。
- 硬换行 → line-block 的 `| ` 前缀（但会顺带破坏短语引用，见 9.3）。
- 独占段落图片的 **title 改写进 `:alt:`，原 alt 改写为 figure caption**，两个属性的语义角色互换。
- 普通文本里的 `|` 被加反斜杠转义为 `\|`。

### 9.3 丢失（输出中无法追踪）

- **所有链接的 title 属性**（内联链接、引用链接、内联图片均丢；仅独占图片的 title 被挪作 alt，属改写而非保留）。
- **引用链接的 label / ref 标签、引用定义表、折叠/快捷/完整形态差异、多引用共享关系**。
- **内联 HTML 锚点的 `href` 目标与标签本身**（`inline_html` 返回空串），仅留纯文本。
- 链接文本中的**内联格式语义**：`*em*`/`**strong**` 降级为字面星号；`` `code` `` 反而破坏引用结构。
- 文本中的 **HTML 标签与实体**：标签删除（可见字符可能减少，如 `a<b>c`→`ac`），实体不展开。
- 含未编码空格而解析失败的链接/图片目标：整条节点不成立，输出退回原始 Markdown 文本，目标不存在。
- 空目标 `<>``、反引号居边、硬换行/代码跨接等情形：下游产生 `problematic` 节点或警告，**链接关系实际失效或目标被错绑到裸 URI**。
- `ruby`、`footnote_ref` 等插件节点在 RST 渲染器无对应方法，**整页渲染直接抛异常**（非降级），含此类节点的链接信息无从输出。
- 危险协议过滤这一**安全语义**：HTML 通道的 `sanitize_url` 防护在 RST 通道不存在，`javascript:`/`data:` 原样透传。

---

## 10. 对“跨节点类型可追踪性”的总体判断

1. **目标 URL 是唯一被稳定保留的核心字段**，但它的可追踪性建立在两个前提上：(a) 节点在解析期成功成立（未编码空格会失败）；(b) 链接文本不含反引号/硬换行等会破坏短语引用定界的字符。任一前提不满足，下游即出现 `problematic` 或目标错绑。
2. **节点类型信息在渲染期被主动抹平**：token 层清晰区分的内联/引用/自动/裸 URL/图片/HTML 锚点，到 RST 层只剩“匿名短语引用”“图片替换/figure”“纯文本（HTML 锚点）”三种归宿，无法从 RST 输出反推 Markdown 源节点类型。
3. **元数据（title、label、引用定义、格式语义）系统性丢失**，且渲染器对文本侧特殊字符缺乏转义，是比 URL 编码更值得关注的风险点——URL 侧有 `escape_url` 兜底，文本侧几乎裸奔。
4. **图片目标采用全局序号的页尾定义机制**，把局部链接改造成全局前向引用，跨段落重排时序号稳定性依赖渲染顺序；title/alt 在 figure 与 substitution 两条路径上行为不一致，下游语义不可预期。

### 改进方向（供参考，非本次改动）

- `link()` 读取并处理 `attrs.title`（RST 可考虑嵌入 title 的可行写法或在无对应语法时显式记录取舍），至少与 HTML/Markdown 通道行为对齐。
- 对链接文本做 RST 内联标记转义/防护，重点是反引号与硬换行：硬换行场景应避免把短语引用拆进 line-block，或改用单行表达式。
- 对空目标、解析失败目标做显式降级（退化为纯文本而非输出非法 `` `x <>`__ ``）。
- 统一内联图片与 figure 的 title/alt 处置策略；为 `ruby`/`footnote_ref` 等插件提供 RST 降级方法，避免整页异常。
- 评估在 RST 通道引入与 HTML 通道一致的协议白名单，避免 `javascript:`/`data:` 无条件透传。
