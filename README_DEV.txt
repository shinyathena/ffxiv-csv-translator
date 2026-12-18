# FF14 屏幕英文 → 官方简体中文 查表翻译器（开发者文档）

> 给玩家的简明版在 [README.md](README.md)；本文件讲实现、接口细节、测试和打包。

把 FF14 屏幕上的英文文本，用解包数据里的**官方简体中文**覆盖/替换。

- 纯查表，不联网、不用模型；匹配到就返回官方中文，匹配不到返回空字符串（不覆盖，屏幕保留英文）。
- 数据来源：[ffxiv-datamining-mixed](https://github.com/InfSein/ffxiv-datamining-mixed)（解包 CSV，含 en / chs 等多语言）。
- 覆盖范围：任务剧情摘要（SEQ）、任务目标（TODO）、系统提示（SYSTEM）、NPC 台词（OTHER，含过场字幕 cut_scene）。
- 两种接入方式：OpenAI 兼容本地 HTTP API（给软件的 Custom API 用），或直接 `import` 当 Python 库用。

---

## 1. 目录结构

```
ffxiv_translate/
├─ README.md                    玩家版使用说明（小白看这个）
├─ README_DEV.md                本文件（开发者）
├─ requirements.txt             第三方依赖清单（本项目为空——纯标准库）
├─ ff14_quest_translate.py      核心：索引 + 匹配 + CLI
├─ ff14_translate_server.py     OpenAI 兼容本地 API（Custom API 接入用）
├─ ff14_translate_test.py       批量模拟 OCR 测试（可选）
├─ ff14_translate_api_test.py   API 自测（可选）
└─ ffxiv-datamining-mixed-master/    数据（必须）
   ├─ en/          英文解包数据（必需）
   │   ├─ quest/  ├─ cut_scene/  ├─ Item.csv  ├─ EventItem.csv  ...
   └─ chs/         简体中文解包数据（必需）
       └─ 同上
```

数据打包时**只保留 `en/` 和 `chs/` 两个目录即可**（ja/de/fr 用不到，可删，省 3/5 体积）：

| 目录 | 大小 |
|---|---|
| 完整 5 语言解包（39,562 个文件） | ≈ 1.1 GB |
| 只留 `en/` + `chs/`（15,820 个文件） | ≈ 422 MB |
| 上游原始 zip | ≈ 217 MB（解压后同左） |

> 数据可用上游 zip 重新获得：
> `https://codeload.github.com/InfSein/ffxiv-datamining-mixed/zip/refs/heads/master`
> 解压出的目录名就是 `ffxiv-datamining-mixed-master`。

---

## 2. 依赖

**只用 Python 标准库**，没有任何第三方包（`requirements.txt` 里只有注释，`pip install -r requirements.txt` 是空操作）。

用到的模块：`csv, json, re, io, os, sys, time, uuid, argparse, difflib, unicodedata, array, collections, http.server, threading`。

环境要求：

- Python **3.10+**（开发/实测用 3.14.6）。
- 内存：约 **340 MB**（峰值 375 MB）；启动时读 CSV 建索引约 **33–36 秒**（一次性，之后常驻）。
- 空载启动 18 MB → 建完索引 340 MB。
- Windows 下建议用 `python -X utf8 ...` 启动，避免控制台编码问题（不加也能跑，默认端口就是 8000）。

---

## 3. 快速开始（API 服务）

```powershell
python -X utf8 ff14_translate_server.py --port 8000
```

启动过程先加载索引（约 35 秒），看到这行才算就绪：

```
entries 292891  load 35.7s
OpenAI-compatible API listening:  http://127.0.0.1:8000/v1   model=ff14-quest-zh
```

在软件的 **Custom API** 设置里填：

| 项 | 值 |
|---|---|
| Base URL | `http://127.0.0.1:8000/v1` |
| Model | `ff14-quest-zh`（随便填也行，响应会回显） |
| API Key | 随便填（服务端不校验） |

服务端接口：

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/v1/models` | 模型列表（OpenAI 格式） |
| POST | `/v1/chat/completions` | 主接口，支持 `stream: true/false` |
| POST | `/v1/completions` | 老式 text completion（顺带兼容） |
| GET | `/health` | 健康检查（返回 entries 数量、uptime） |

`/v1` 前缀可带可不带（`/chat/completions` 也注册了），所以 Base URL 填
`http://127.0.0.1:8000` 或 `http://127.0.0.1:8000/v1` 都能用。

请求示例：

```json
POST /v1/chat/completions
{
  "model": "ff14-quest-zh",
  "messages": [{"role": "user", "content": "Athelyna wishes you to reaffirm your desire to join the Archers' Guild."}]
}
```

响应严格按 OpenAI `chat.completion` 格式：

```json
{
  "id": "chatcmpl-208b1c6526b64e41962d54cf62de61dc",
  "object": "chat.completion",
  "created": 1797582687,
  "model": "ff14-quest-zh",
  "choices": [{
    "index": 0,
    "message": {"role": "assistant", "content": "弓箭手行会接待处的艾塞丽娜，在为冒险者办理入会的手续时，需要确认一下冒险者的决心。"},
    "finish_reason": "stop"
  }],
  "usage": {"prompt_tokens": 15, "completion_tokens": 19, "total_tokens": 34}
}
```

要点：

- `choices[0].message.content` 就是中文译文。
- **未命中时 `content` 是 `""`**（空串）→ 覆盖层不绘制，屏幕保留原英文。
- 多个 `messages` 时只取 `role=user` 的内容（system/assistant 忽略）；content 支持字符串或 OpenAI 数组。
- `stream: true` 返回 SSE：若干 `chat.completion.chunk` + `data: [DONE]`。
- 响应头带调试字段：`X-FF14-Method`（exact/exact_loose/fuzzy/none）、`X-FF14-Score`、`X-FF14-Key`、`X-FF14-Kind`，不影响响应体。
- 其它参数（`temperature`、`max_tokens` 等）一律忽略。

### 3.1 Python 直接调用

```python
from ff14_quest_translate import QuestTranslator

tr = QuestTranslator.from_csv(
    ["ffxiv-datamining-mixed-master/en/quest",
     "ffxiv-datamining-mixed-master/en/cut_scene"],
    ["ffxiv-datamining-mixed-master/chs/quest",
     "ffxiv-datamining-mixed-master/chs/cut_scene"],
)

r = tr.translate("Athelyna wishes you to reaffirm your desire to join the Archers' Guild.")
# {'zh': '弓箭手行会接待处的艾塞丽娜，……决心。', 'score': 1.0,
#  'method': 'exact', 'key': 'TEXT_CLSARC000_00021_SEQ_00', 'kind': 'SEQ'}
```

`translate()` **永远返回 dict**；未命中时：

```python
{'zh': '', 'score': 0.0, 'method': 'none', 'key': None, 'kind': None}
```

（`zh` 为空串 → 不覆盖屏幕。）
`from_csv` 只在启动时调一次；不要每次翻译都重建（35 秒）。

### 3.2 命令行

```powershell
# 自检
python -X utf8 ff14_quest_translate.py selftest

# 单条查询
python -X utf8 ff14_quest_translate.py query "Athelyna wishes you to ..."

# 批量翻译 OCR JSON
python -X utf8 ff14_quest_translate.py translate -i ocr.json -o out.json

# 只查任务剧情摘要（SEQ），不读 cut_scene
python -X utf8 ff14_quest_translate.py --kinds SEQ --no-cutscene query "..."

# 调阈值（默认 0.82）
python -X utf8 ff14_quest_translate.py --threshold 0.8 query "..."
```

注意：`--en-root / --chs-root / --kinds / --no-cutscene / --threshold` 这些**全局参数要写在子命令之前**
（`ff14_quest_translate.py --kinds SEQ query "..."`，不能放到 `query` 后面）。

`--kinds` 可取值：`SEQ,TODO,SYSTEM,OTHER`（不填 = 全部）。
其中 `SEQ`=任务日志剧情摘要，`TODO`=任务目标，`SYSTEM`=系统提示，`OTHER`=NPC 台词/过场字幕。

### 3.3 OCR JSON 输入格式

`translate -i` 吃这些形状：

```json
["文本1", "文本2"]
```
或
```json
{"items": [{"text": "文本1"}, {"text": "文本2", "bbox": [0,0,100,40]}]}
```

- 顶层键支持：`items / results / blocks / lines / texts / data / regions`（没有就当作单条）。
- 每项文本字段支持：`text / en / english / content / line / raw`，或 `lines`（字符串数组，会用空格拼起来）。
- 输出 `{"results": [ ... ]}`，每条包含：`text`（原文）、`zh`（译文/空串）、`score`、`method`、`key`、`kind`、`source`（原 item，dict 时）。

---

## 4. 匹配逻辑（怎么对应的）

1. **norm_text**：NFKC 归一 → 小写 → 引号/破折号/省略号统一（`’`→`'`、`…`→`...`）→ 去掉残留 `<...>` 标记 → 空白折叠（`\s+`→空格，所以换行/多行/多空格都不影响）。
2. **exact**：norm 完全相同 → `score=1.0, method='exact'`
3. **exact_loose**：只保留字母数字后再比（抗标点/空格差异）→ `method='exact_loose'`
4. **fuzzy**：取查询里的稀有词做倒排候选（≤80 条），`difflib.SequenceMatcher.ratio()` ≥ 阈值（默认 0.82）→ `method='fuzzy'`
5. **fuzzy_partial**：查询 ≥15 字符、命中字符占比 ≥0.9 → `method='fuzzy_partial'`

未命中 → `method='none'`, `zh=''`。
所以屏幕上的行折行成 3 行/4 行、省略号写成 `...` 或 `…`、引号是弯的、大小写变化，都不影响匹配。

**同一句英文对应多个 key（重复条目）**：中文译文可能不同。
规则：若组内最长/最短译文长度差 ≤ 30%，取**最短**那条；否则回退到**众数**（出现次数最多，并列取较长）。
（实测样例：`Speak with Yugiri.` 曾因最短选到「对话」，加护栏后回退为「和夕雾对话」。）

---

## 5. 解包文本里的引用（SeString 富文本）

CSV 里的文本带游戏富文本标记，建索引时统一处理：

| 标记 | 处理 |
|---|---|
| `<Sheet(表名, rowId, field)>` | 查 `chs|en/<表>.csv` 第 `field+1` 列换成名称（如 `<Sheet(EventItem,2001466,0)/>` → 黑兔堂的收据） |
| `<SheetEn(...)>` | 英文侧专用（5 参，第 4 参 =2 取 Plural 列，否则 Singular）；row 多是 `IntegerParameter` 动态值 → 占位 |
| `<Split(...)>` | 取第 1 段内容 |
| `<If(cond)>A<Else/>B</If>` | 取 then 分支 A |
| `<Switch><Case(n)>` | 取第一个 Case |
| `<Highlight>` `<Emphasis>` `<Value>` `<ResetTime>` | 去标签留文字 |
| `<UIForeground>…</UIForeground>` `<UIGlow>` `<Gui(...)>` `<CommandIcon(...)>` | 整段/整标签删除 |
| `ObjectParameter(1)` `PlayerParameter(n)` `IntegerParameter(n)` `Time(...)` | 运行时参数，静态解不了 → 占位 `…` |

用到的表：`Item`(=`ItemMP`/`ItemHQ`)、`EventItem`、`EObj`(→`EObjName`)、`BNpcName`、`ClassJob`、`Addon`、`Town`、`Race`、`TextCommand`、`ContentFinderCondition`、`GCRank*MaleText`、`ENpcResident` 等，按需懒加载。

---

## 6. 数据规模 / 性能

- 索引条目：**292,891**（quest 266,148 + cut_scene 26,743）。
  kind 分布：OTHER 239,034 / SEQ 24,153 / TODO 20,372 / SYSTEM 9,332。
- 启动加载：35 秒左右（每次启动重新读 CSV，不落盘缓存）。
- 常驻内存：约 340 MB（峰值 375 MB）。
- 单条 `translate()`：毫秒级。
- 覆盖度（500 条随机模拟 OCR 测试，seed 20261218..22）：
  `ok 452 / dup 45 / wrong 0 / miss 3`（90.4% 命中原 key，9% 同英文多 key，0.6% 未命中→空串）。

---

## 7. 注意点（重要）

1. **红框别框姓名/UI**。说话人名牌（如 `Wystan`）不在文本单元格里；只框正文那几行。框进去了通常也能 fuzzy 命中，但没必要。
2. **换行 / 行数不影响匹配**。CSV 一行 = 对话框一页/一段，屏幕 3、4 行只是自动折行；`\n` 会被折叠成空格。
3. **一行超 4 行会被分页**（极少见）。下一页落到下一条 key（`..._53`、`..._54`），按当前页拍到的文本匹配即可；如果只截到半页，靠 fuzzy 兜。
4. **未命中返回 `""`，不要覆盖**。覆盖层请判断 truthy，空串就什么都不画。
5. **中文与英文剧本偶尔不一致**：少数老 ARR 任务英文被重写过，同 key 的 chs 实际对应日文版台词（例：`TEXT_SUBWIL066_00320_WYSTAN_000_52`）。这是官方中文本身如此，按需求仍输出官方中文即可，不是匹配错。
6. **运行时参数占位 `…`**：`ObjectParameter(1)`（玩家名）、`PlayerParameter(n)`、`IntegerParameter(n)` 等在 CSV 里只有占位，屏幕上是实际值。带这些的条目（SEQ 约 3.3%、TODO 0.9%、SYSTEM 18%、OTHER 约 40%）可能只能 fuzzy 命中或走空串。
7. **启动慢不是卡死**：35 秒左右，看到 `listening` 或 `entries ...` 输出才算好。不要每次翻译都重建索引——常驻一次。
8. **端口占用**：`OSError [WinError 10048]` → 换 `--port`。局域网访问用 `--host 0.0.0.0`。
   **Windows 提示**：`HTTPServer` 开了 `SO_REUSEADDR`，Windows 上允许**两个进程同时绑同一个端口**而不报错；起多了会看到多个 `python` 进程都在听 8000（`Get-Process python` 可查）。开服务前确认没有旧的残留实例。
9. **Windows 控制台**：用 `python -X utf8` 启动；PowerShell 里避免把中文塞进 `python -c "..."`（会被编码损坏）。
10. **并发**：服务用 `ThreadingHTTPServer`，translator 只读共享，可并发调用。
11. **文件大小**：`Item.csv` ~19MB 会在首次用到该表时读一次并缓存（几秒）；`--kinds` 过滤在构建前生效。
12. **不要删 `en/`、`chs/` 根下的表 CSV**（`Item.csv`、`EventItem.csv` 等），不只是 `quest/`。

---

## 8. 测试

```powershell
# 500 条随机抽样（100 条 × 5 轮），模拟屏幕 OCR 噪声，产出 md+json 报告
python -X utf8 ff14_translate_test.py --n 100 --runs 5 --seed 20261218

# API 自测（起本地服务，测 /v1/models、chat、stream、completions、错误路径）
python -X utf8 ff14_translate_api_test.py
```

产物：`ff14_translate_test100_report.md`、`ff14_translate_test100_results.json`。
最近一次：500 条 → ok 452 / dup 45 / wrong 0 / miss 3；方法分布 exact 327、exact_loose 18、fuzzy 152、none 3。
API 自测：13 PASS / 0 FAIL。

---

## 9. 打包传输

**最小可运行集**（约 425 MB，其中数据 422 MB）：

```
README.md
README_DEV.md
requirements.txt
ff14_quest_translate.py
ff14_translate_server.py
ffxiv-datamining-mixed-master/en/
ffxiv-datamining-mixed-master/chs/
```

可选一起带：`ff14_translate_test.py`、`ff14_translate_api_test.py`、两份报告（`ff14_translate_test100_report.md` / `.json`）。

**不用打包**：`ffxiv-datamining-mixed-master/ja|de|fr`、`ffxiv-datamining-mixed-master/scripts`、
`ff14_quest_index.pkl.gz`（老版本遗留，已废弃）、`.cowork-temp/`、`.playwright-cli/`、`node_modules/` 等。

Windows 打包命令（在项目目录的上一层执行）：

```powershell
Compress-Archive -Path ffxiv_translate\* -DestinationPath ffxiv_translate.zip -CompressionLevel Optimal
```

解压后在该目录执行 `python -X utf8 ff14_translate_server.py --port 8000` 即可，不需要额外配置。
（代码里所有默认路径都是相对脚本所在目录解析的，跟当前工作目录无关。）

---

## 10. 常见问题（FAQ）

**Q: 问一个没在数据里的句子，返回什么？**
`{"zh": "", "score": 0.0, "method": "none", ...}`，API 里 `content` 为 `""`。

**Q: 怎么改善「没命中」？**
- 抓取框别带姓名/按钮文字；
- 确认数据目录在、`/health` 返回的 `entries` 是 292,891 左右；
- 可试 `--threshold 0.78`（更低更容易命中，也有误配风险）。

**Q: 可以用在别的语言/别的游戏吗？**
流程通用，但表名、CSV 结构、文本 key 都是 FF14 专用；其它游戏得改 `_iter_pairs` 与表名映射。

**Q: 为什么 `translate` 的结果里会有 `\n`？**
中文原文本身多行（原文本就分行）。覆盖时按需处理折行。

**Q: 用哪个模型名？**
`ff14-quest-zh`（默认）；传什么 model 都接受，响应会回显你传的 model 名。

**Q: 数据版本变了怎么办？**
重新下载上游 zip 覆盖 `ffxiv-datamining-mixed-master/` 即可；匹配逻辑按 key 自适应。