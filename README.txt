# FF14 屏幕英文 → 官方中文（使用说明）

这是给玩家用的简明版本。照着做就行，不需要懂代码。

## 这是什么

把 FF14 游戏屏幕上的英文文字（任务剧情、任务目标、NPC 对话、过场字幕）自动换成官方简体中文。
本地查表实现：不联网、不调模型、不用注册。

## 一次性准备

1. 电脑上有 Python 3.10 或更新版本即可（命令行里 `python --version` 能打印版本号就行）。
   **不需要安装任何第三方包**。

2. 下载ff14 csv解包文件“ffxiv-datamining-mixed-master“并解压。
   https://github.com/InfSein/ffxiv-datamining-mixed

3. 下载屏幕捕捉翻译软件
   https://github.com/thanhkeke97/RSTGameTranslation

4. 确认目录里同时有这三样：
   - `ff14_translate_server.py`（启动入口）
   - `ff14_quest_translate.py`（翻译核心，server 会 import 它，缺了启动会报 ModuleNotFoundError）
   - `ffxiv-datamining-mixed-master`（数据文件夹）


## 启动（就一条命令）

在解压出来的目录里（地址栏输入 `powershell` 回车即可开），执行：

```powershell
python -X utf8 ff14_translate_server.py --port 8000
```

等 **1分钟左右**（第一次在加载数据），窗口出现这一行就是好了：

```
OpenAI-compatible API listening:  http://127.0.0.1:8000/v1   model=ff14-quest-zh
```

**这个窗口不要关**，关了服务就停了。用完按 `Ctrl+C` 或直接关窗口。

## 在软件里填（Custom API）

| 项目 | 填什么 |
|---|---|
| Base URL | `http://127.0.0.1:8000/v1` |
| Model | `ff14-quest-zh` |
| API Key | 随便填，比如 `123`（服务端不校验） |

（如果软件会自动补 `/v1`，Base URL 只填 `http://127.0.0.1:8000` 也可以，两种都支持。）

## 怎么确认它活没活

浏览器打开 <http://127.0.0.1:8000/health>，能看到：

```json
{"status": "ok", "model": "ff14-quest-zh", "entries": 292891, "uptime": 12}
```

`entries` 是 **292891** 就对了。

## 使用小贴士

- 红框只框**正文**，别把说话人名字（比如 Wystan）和图标、按钮框进去。
- 屏幕上的字折成 3 行、4 行都没关系，能正常匹配。
- 翻译结果为空 = 没匹配上 → **不会覆盖**，屏幕继续显示英文，属于正常现象。
- 启动那 30–40 秒是在加载数据，不是卡死。
- 想换端口：`--port 8001`，软件里的 Base URL 也跟着改成 8001。

## 常见问题

**Q：软件里没反应/没翻译？**
先浏览器打开 /health：`entries` 不是 292891，多半是 `ffxiv-datamining-mixed-master` 没和 `ff14_translate_server.py` 放在同一层；或者还在启动的 30–40 秒里。

**Q：提示端口被占 / “only one usage of each socket address”？**
换个端口：`python -X utf8 ff14_translate_server.py --port 8001`，软件里 Base URL 同步改 8001。

**Q：需要联网吗？**
不需要，完全本地离线。

**Q：想改代码 / 看原理 / 跑测试？**
看开发者文档 [README_DEV.md](README_DEV.md)。