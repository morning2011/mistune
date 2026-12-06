# Mistune 内联强调标记的配对机制

分析对象：`src/mistune/_inline/emphasis.py`、`src/mistune/inline_parser.py`、
`src/mistune/_inline/delimiters.py`（基于当前 `task/227` 分支代码）。

问题背景：强调标记 `*`/`_` 紧挨着代码片段（`` ` ``）、转义字符（`\*`、`\_`）等
其他内联结构时，标记的"成对边界"容易看错——某个 `*` 到底属于强调范围，还是
属于代码/转义产生的普通文本。本文说明 mistune 如何把这些标记切成定界 run、
如何判定左右侧翼（flanking）、如何为 closer 回溯配对 opener，并追踪**最终强调
范围**以及**未配成对的标记文本最终流向何处**。

---

## 1. 两阶段架构：先扫描成 token，再统一配对

mistune 不在正则命中的瞬间完成强调配对，而是分两步走。

**阶段一：词法扫描（`InlineParser.parse`，`inline_parser.py:280`）**

- 规则 `emphasis` 的正则只有 `[*_]+`（`inline_parser.py:68`），命中后
  `parse_emphasis` 不做任何配对，只把整段 run 原样存成 text token
  （`inline_parser.py:209-212`）。
- `escape` 规则 `(?:\\<punct>)+` 优先级排在最前（`DEFAULT_RULES` 第一位，
  `inline_parser.py:81-91`）。`parse_escape` 调 `unescape_char` 剥掉反斜杠，
  然后以 **`parse_emphasis=False`** 写入 text token，该 token 带
  `_emphasis=False` 标记（`inline_parser.py:164-168`、`274-278`）。
- `codespan` 规则通过 `DelimiterScanner.code_end` 找到等长反引号收尾，整段
  代码（含其中的 `*`/`_`）存成 `codespan` token，内部字符完全不参与强调
  （`inline_parser.py:214-225`，`delimiters.py:20-33`）。
- 链接、自动链接、行内 HTML、换行等各自产生自己的 token 类型。

**阶段二：配对收口（`finalize_emphasis_tokens`，`emphasis.py:74`）**

段落内联扫描结束后，`InlineParser.finalize_tokens` 调用
`finalize_emphasis_tokens`（`inline_parser.py:324-326`），所有 `*`/`_` 的
侧翼判定与配对都在这里、对完整的 token 流一次性完成。这正是"标记挨着代码或
转义时边界不偏移"的根本保证：**配对看到的是结构化后的 token 流，而不是原始
字符串**。

---

## 2. 重建源串：把 token 流拼回一条带哨兵的字符串

侧翼判定需要知道每个 run 左右相邻的字符，但相邻字符可能在另一个 token 里
（前一个 token 是转义文本、codespan、换行……）。`_emphasis_source_text`
（`emphasis.py:194-203`）把整个 token 流重建为一条字符串：

| token 类型 | 重建为 |
|---|---|
| `text` | 其 `raw` 原文 |
| `softbreak` / `linebreak` | `\n` |
| 其他一切（codespan、link、inline_html、image…） | 单个 `￼`（对象替换字符，非字母数字非空白） |

非文本 token 被压成一个"占位字符"，意味着它在侧翼判定里被当作**非空白、非
字母数字的标点**处理，但它内部的任何 `*`/`_` 都不可见、不可能被切成定界 run。

同时 `_coalesce_emphasis_text`（`emphasis.py:102-126`）先把相邻的同类 text
token 合并；`_emphasis` 模式不同（可强调 vs 转义产生的不可强调）或跨越实体
边界（`is_entity_boundary`，如 `&` + `copy;`，`emphasis.py:12-13`）时不合并，
避免把 HTML 实体从中间切断。

### 2.1 转义字符如何影响相邻 run 的边界

转义产生的 text token 带 `_emphasis=False`，`_split_text_token`
（`emphasis.py:212-240`）**跳过它、不扫描其中的 `*`/`_`**，所以转义出来的
`*` 永远不会注册为定界符；但它的字符仍出现在重建源串里，成为相邻真正 run
的"前一字符/后一字符"，参与侧翼判定。

以 `` \**foo**`` 为例（实测，脚本外验证见下）：

1. 扫描得到两个 text token：`{"raw":"*","_emphasis":False}`（反斜杠已剥除）
   与 `{"raw":"**foo**"}`。
2. 重建源串 = `***foo**`。第二个 token 内部在索引 1 处切出长度 2 的 `**`
   run——**注意 run 长度按 token 边界计算，不含前面那个转义 `*`**，但侧翼
   判定看到的前一字符是那个转义 `*`。
3. 该 run 的 `can_open=True, can_close=False`（前一字符 `*` 是标点、后一字符
   `f` 是字母数字，满足 left-flanking 但不满足 right-flanking）。

### 2.2 一个实测可见的偏差：`*` 与 `_` 在转义紧邻时不对称

重建源串把转义字符与真正的 run 拼在同一连续标记串里，会改变 run 邻接字符的
类别，进而产生与 CommonMark 参考算法不同的输出（仓库自带 653 条 commonmark
fixture 全部通过，但该具体输入不在 fixture 中）：

| 输入 | mistune 实际输出 | 说明 |
|---|---|---|
| `` \**foo**`` | `*<em>foo</em>*` | 重建为 `***foo**`，opener 前邻 `*`（标点），opener 只能开不能关，与纯 closer 按 use_length=1 配成 em，两侧各剩一个字面 `*` |
| `` \___foo__`` | `_<strong>foo</strong>` | 重建为 `____foo__`，`_` 受词内规则约束但此处前邻 `_` 非字母数字，run 同时 can_open+can_close，配成 strong，前面剩一个字面 `_` |

CommonMark 的定界 run 是在**原始字符串**上按最大连续序列切的（转义 `*` 与
后续 `**` 同属一个长度 3 的 run），而 mistune 按 text-token 边界切 run、再用
重建源串只做侧翼判定。两种切法在"转义标记紧接同标记 run"时会给出不同的 run
长度/侧翼组合。这是当前实现值得记录的边界行为，而非普遍错误——常规的
`` \*not emphasis\*``、`` *\** ``、`` **\*** ``（commonmark 例 436、439）均与
规范一致。

---

## 3. 定界 run 的切分与侧翼（flanking）判定

`_split_text_token`（`emphasis.py:212-240`）对每个可强调 text token：

1. 非 `*_` 字符累积成普通 text part；
2. 遇到 `*` 或 `_` 就吞掉连续相同标记得到一个 run，长度 = 连续标记数；
3. 在重建源串上计算 `can_open` / `can_close`；
4. 两者都为 False 的 run 不注册定界符（连 delimiter 都不进），只留 text part；
   否则生成一条 `_Delimiter(index, marker, length, can_open, can_close,
   orig_length=length, order)`（`emphasis.py:16-26`）。`orig_length` 保存
   原始 run 长度，供部分消费后的 mod-3 规则使用。

侧翼规则在 `_can_open_emphasis` / `_can_close_emphasis`
（`emphasis.py:419-440`），与 CommonMark 逐字对应。记 run 前一字符为
`previous`、后一字符为 `next_char`（串首/串尾用 `\n` 充当空白哨兵）：

**Left-flanking（can_open）**

1. `next_char` 是空白 → False；
2. `next_char` 是标点，且 `previous` 既非空白也非标点 → False；
3. 其余 True；
4. 额外的 `_` 词内规则：marker 为 `_` 且 `previous`、`next_char` 都是
   字母数字 → False。

**Right-flanking（can_close）** 为镜像规则：

1. `previous` 是空白 → False；
2. `previous` 是标点，且 `next_char` 既非空白也非标点 → False；
3. 其余 True；
4. `_` 词内规则同上（两侧均字母数字 → False）。

`_is_punctuation`（`emphasis.py:443-444`）定义为"非空白且非字母数字"，因此
重建源串里的 `￼` 占位符（codespan/链接等）按标点参与判定。实测：

- `` `*not em*` `` → 整段是一个 codespan token，内部 `*` 完全不进定界表，
  输出 `<code>*not em*</code>`。
- `` *foo `*` bar* `` → 两个 `*` run 注册为定界符，中间的 codespan 压成
  标点占位；两个 run 分别通过侧翼判定，配成 `<em>foo <code>*</code> bar</em>`。
- `foo_bar_baz` → 两个 `_` run 的两侧都是字母数字，词内规则使
  can_open/can_close 全 False，不注册，整体保持字面文本。
- `foo*bar*baz` → `*` 没有词内规则，正常配成 `foo<em>bar</em>baz`。
- `5*(6-3)*` → 第一个 `*` 后邻 `(`（标点）、前邻 `5`（字母数字），
  left-flanking 第 2 条否决 → 不能开；没有合法 opener，全部留字面。

---

## 4. 配对主循环：为 closer 回溯最近的 opener

核心在 `_process_emphasis_delimiters`（`emphasis.py:249-297`）。

### 4.1 数据结构：parts + delimiters + Fenwick 索引

- `parts`：交替存放 text part 与非文本 token，定界 run 本身也是一个 text
  part，`_Delimiter.index` 指向它在 parts 中的位置。
- `_DelimiterIndex`（`emphasis.py:29-71`）解决"配对成功后 parts 被切片替换、
  后续 delimiter 持有的 index 失效"问题：一棵 Fenwick 树累计被折叠掉的 part
  数，`current()` 随时算出定界符在当前 parts 中的实时下标；并查集
  （`deactivate`/`deactivate_range`）负责把已消费或被吞掉的定界符标记失效，
  避免 O(n²) 重写列表。

### 4.2 主循环步骤

`closer_pos` 从左到右扫 delimiters，只处理 `can_close` 且 `length>0` 的
（`emphasis.py:257-261`）：

1. **找 opener**：`_find_emphasis_opener`（`emphasis.py:300-317`）从
   closer 左侧紧邻位置向左线性回溯，要求同 marker、`can_open`、`length>0`、
   且通过 mod-3 兼容检查（见 4.3），取**最近**的一个——这是 CommonMark 的
   "nearest opener" 规则，决定嵌套时的配对形状。
2. **失败记忆 `openers_bottom`**：没找到 opener 时，以
   `(marker, length % 3, can_open)` 为键记录当前 closer 位置为该键的搜索
   下界（`emphasis.py:263-267`）。后续同键 closer 无需再扫这段已知无解的
   区间，把整体复杂度压向近线性。
3. **决定消费长度**：`_get_emphasis_use_length`（`emphasis.py:320-332`）——
   opener 与 closer 当前长度都 ≥2 时优先消费 2 个（strong），否则消费 1 个
   （em）；但还要用 `_has_strong_enabled` / `_has_emphasis_enabled`
   （`emphasis.py:390-395`）确认两侧 text part 里确实还剩足够的标记字符，
   不够则降级或放弃。
4. **内容校验**：`_get_emphasis_children`（`emphasis.py:335-352`）要求
   `_has_emphasis_content` 为真——opener 与 closer 之间至少有一个"非 text 或
   raw 非空"的 part。空串、纯空 text 不算内容（实测 `**`、`a ** b` 不产生
   强调），但 `*()*` 里的标点 text、codespan 占位都算内容。另有
   `max_depth`（默认 20）通过 `token_depth` 限制嵌套深度，超限返回 None、
   该 closer 放弃配对。
5. **应用匹配** `_apply_emphasis_match`（`emphasis.py:355-387`）：
   - 从 opener text part 尾部削掉 `use_length` 个标记，从 closer text part
     头部削掉同样数量（`raw[:-n]` / `raw[n:]`），**削剩的标记字符仍留在
     text part 里**；
   - 两者之间的 parts 整体替换为一个 `{"type": "strong"|"emphasis",
     "children": [...]}` 节点；
   - Fenwick 树登记折叠量、并查集停用被包裹区间内的定界符；
   - 两个 run 的 `length` 各自减去消费量；归零时关闭 can_open/can_close 并
     停用，**非零的残余 run 保留定界符身份，可继续参与后续配对**。
6. 配对后 `closer_pos` 回退到 `max(opener_pos, openers_bottom)`
   （`emphasis.py:294-297`），重新尝试，使残余 run 能与更左/更右的 run
   再次组合。

### 4.3 mod-3 规则（`_can_match_emphasis_delimiters`，`emphasis.py:411-416`）

仅当 **opener 也能 close 或 closer 也能 open**（即至少一方是"双向"定界符）
时才启用：

```
(open_orig + close_orig) % 3 != 0  或  两者各自 % 3 == 0
```

注意用的是 `orig_length` 而非消费后的当前长度——这正是 `_Delimiter` 单独保存
`orig_length` 的原因，也是 `fix-commonmark.txt:76-89` 两个用例
（`*a***a*`、`*foo***bar*`）所固定的行为：长度 3 的 run 被消费 1 个后剩 2，
仍按原始长度 3 参与 mod-3 判定。纯 opener（不能 close）配纯 closer（不能
open）时该规则直接放行。实测：

- `**foo*bar**` → 双向 run 组合受 mod-3 约束，最终 `<strong>foo*bar</strong>`。
- `***foo***` → 先内层 strong 再外层 em，输出 `<em><strong>foo</strong></em>`。
- `a ***(foo*** )`（CommonMark 经典例）→ `<em><strong>(foo</strong></em> )`，
  右侧残余 `)` 与空格留在强调外。

### 4.4 稠密快速路径 `_process_dense_emphasis`（`emphasis.py:129-173`）

对 `*a*b*c*` 这类"定界符与 text 严格交替、全部长度 1、同一种 marker"的扁平
输入，主循环的反复回溯是浪费。满足严格条件（≥4 个定界符、parts 数恰好为
定界符数的 2 倍、每个定界符两侧都是 text 等）时一次性按相邻成对直接生成
节点；任一条件不满足（如中间夹 codespan，实测 `*a* `x` *b*` 即快速路径
返回 False 回退主循环）则透明回退到 4.2 的通用算法，输出不变。

---

## 5. 最终强调范围与未配对文本的去向

一次完整配对结束后，`_merge_text_tokens`（`emphasis.py:447-466`）做最后收口。

### 5.1 最终强调范围由什么决定

一个 `emphasis`/`strong` 节点的 children = 配对成功时 opener 与 closer
**两个 text part 之间的全部 parts**（`emphasis.py:349`、`373`），可能包含：

- 普通文字 text part；
- codespan、link、inline_html 等完整非文本 token（它们在重建源串里只是占位，
  在 AST 里原样保留为子节点）；
- 嵌套的 emphasis/strong 节点（内层先配对完成后已变成容器 token）；
- softbreak/linebreak（实测 `*foo\nbar*` 的换行留在 em 内部）。

标记字符本身不属于内容：消费掉的 `*`/`_` 已从 opener/closer 的 raw 中削除。

### 5.2 未配成对的标记去哪了

**没有任何标记被静默丢弃。** 所有未被消费的 `*`/`_` 始终保留在 text part 的
`raw` 字符串里，最终经 `_merge_text_tokens` 合并回普通 text token，渲染时由
`HTMLRenderer.text` 做 HTML 转义后原样输出（`renderers/html.py:115-118`）。
具体有几种情形：

1. **侧翼判定失败、未注册定界符**：如 `foo_bar_baz` 的 `_`、`a * b * c`
   中被空白夹住的 `*`——从一开始就是普通 text，合并后整体输出字面量。
2. **注册了定界符但找不到合法 opener/closer**：如 `*a **b`，两个 run 都
   没有可配对的右侧 closer，主循环结束后标记仍在各自 text part 中，合并为
   单个 text token `*a **b` 原样输出。
3. **内容为空或深度超限被拒**：被拒的 closer 不消费任何字符，标记留字面；
   深度超限时实测 `*a **b** c*` 在 `max_nested_level=1` 下输出
   `*a <strong>b</strong> c*`——内层能配的照配，外层一对 `*` 退回字面文本。
4. **run 部分消费后的残余**：如 `**foo*` → 长度 2 的 opener 只消费 1 个，
   剩 1 个 `*` 留在 opener text part，输出 `*<em>foo</em>`；`*foo**` 对称地
   输出 `<em>foo</em>*`。
5. **转义产生的字面标记**：带 `_emphasis=False` 的 token 永不进定界表，
   经 `_clean_emphasis_token`（`emphasis.py:185-191`）剥掉内部标记后作为
   普通 text 输出，如 `` \*not emphasis\* `` → `*not emphasis*`。
6. **空 text part 的清理**：配对削切可能产生 `raw == ""` 的 text part，
   `_merge_text_tokens` 直接跳过空 part（`emphasis.py:452-454`），所以 AST
   里看不到空字符串节点；而实体边界（`&…;`）两侧的 text 不合并，防止实体
   被拆开（`emphasis.py:455-457`）。

### 5.3 端到端流向一览

```
原始内联源
  │  InlineParser 词法扫描（escape / codespan / emphasis 正则…）
  ▼
token 流：text(可带 _emphasis=False)、codespan、link、break…
  │  finalize_emphasis_tokens
  ├─ 重建源串（非文本 token → ￼ 标点占位）
  ├─ 切 run + 侧翼判定 → _Delimiter（不合格的 run 不注册，字符留 text）
  ├─ 稠密快速路径或通用配对主循环
  │     ├─ 成功：削除两端标记，区间 parts 包成 emphasis/strong 节点
  │     └─ 失败/残余：标记留在 text.raw，定界符停用或保留待再配
  └─ _merge_text_tokens：空 part 丢弃、相邻 text 合并（实体边界除外）
        │
        ▼
最终 AST：强调节点（children 为配对区间内的全部 token）
        + 普通 text token（所有未配对/残余/转义的 *_ 字面量，渲染时转义输出）
```

## 6. 关键结论

1. **边界不偏移靠的是 token 隔离，不是字符串技巧**：codespan 内的 `*_` 根本
   不进定界表；转义产生的 `*_` 以 `_emphasis=False` 跳过切分。配对只在
   结构化 token 流上进行。
2. **配对形状 = 最近合法 opener + 侧翼规则 + mod-3 规则**，全部对齐
   CommonMark；`orig_length` 保证部分消费后 mod-3 判定仍正确。
3. **Fenwick 树 + 并查集 + openers_bottom** 让 parts 折叠后无需重排定界符、
   失败回溯不重复扫描，配合稠密快速路径把最坏情况压到近线性。
4. **未配对标记零丢失**：它们始终是 text token 的 raw 内容，最终作为字面
   文本转义渲染；唯一与 CommonMark 参考实现有出入的可观察情形是
   "转义标记紧接同标记 run"（如 `` \**foo**``），根源是 run 按 text-token
   边界而非原始字符串最大序列切分，侧翼判定又在拼接后的重建源串上进行。
