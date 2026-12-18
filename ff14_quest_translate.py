# -*- coding: utf-8 -*-
"""ff14_quest_translate.py

FFXIV 任务文本 / 过场字幕 英->中 对照查询器（直接读 ffxiv-datamining-mixed 的 CSV）。

用法:
    # 翻译 OCR JSON（默认读 quest + cut_scene，启动时现建索引）
    python ff14_quest_translate.py translate -i ocr.json -o out.json

    # 单条查询
    python ff14_quest_translate.py query "Athelyna wishes you to ..."

    # 只看某类文本：--kinds 放在子命令之前
    python ff14_quest_translate.py --kinds SEQ query "..."

    # 不要过场字幕
    python ff14_quest_translate.py --no-cutscene translate -i ocr.json -o out.json

Python:
    from ff14_quest_translate import QuestTranslator
    tr = QuestTranslator.from_csv(DEFAULT_EN_DIRS, DEFAULT_CHS_DIRS)
    r  = tr.translate("Athelyna wishes you ...")

文本里的富文本标记（<Sheet(EventItem,2001466,0)/> 等）在索引构建时统一展开：
    - <Sheet(SheetName,rowId,field)>  -> 查对应表的该列，换成本文名
    - <If()>…<Else/>…</If> / <Switch>/<Case>/ -> 取 then 分支 / 第一个 Case
    - <Highlight>、<UIForeground>…</UIForeground>、<Emphasis> 等样式标签 -> 去掉标签保留内文
    - ObjectParameter(1)、PlayerParameter(n) 等运行时参数 -> 用「…」占位
"""

from __future__ import annotations

import argparse
import csv
import difflib
import io
import json
import os
import re
import sys
import unicodedata
from array import array
from collections import Counter

# --------------------------------------------------------------------------
# 规范化
# --------------------------------------------------------------------------

_QUOTE_MAP = str.maketrans({
    "’": "'", "‘": "'", "“": '"', "”": '"',
    "–": "-", "—": "-", "…": "...", "\u00a0": " ", "\u3000": " ",
})
_TAG_RE = re.compile(r"<[^<>]{1,200}>")
_WS_RE = re.compile(r"\s+")
_WORD_RE = re.compile(r"[a-z']{3,}")


def norm_text(s: str) -> str:
    """匹配用规范化：小写、去换行、统一引号、去残留标记。"""
    s = unicodedata.normalize("NFKC", s)
    s = s.translate(_QUOTE_MAP)
    s = _TAG_RE.sub(" ", s)
    s = s.lower()
    s = _WS_RE.sub(" ", s)
    return s.strip()

def loose_key(s: str) -> str:
    """只保留字母数字：抗标点/空格/换行差异。"""
    return re.sub(r"[^a-z0-9]+", "", s)

def kind_of(key: str) -> str:
    if "_SEQ_" in key:
        return "SEQ"        # 任务日志剧情摘要
    if "_TODO" in key:
        return "TODO"       # 任务目标/步骤
    if "SYSTEM" in key:
        return "SYSTEM"     # 系统提示
    return "OTHER"          # NPC 台词 / 走场字幕 / BATTLETALK 等

# --------------------------------------------------------------------------
# 富文本标记（SeString）解析
# --------------------------------------------------------------------------

# <Sheet(SheetName,rowId,field)>  —— 允许参数里有嵌套括号（如 PlayerParameter(70)）
_SHEET_RE = re.compile(r"<Sheet\(((?:[^()]|\([^()]*\))*)\)\s*/?>")
_SHEET_EN_RE = re.compile(r"<SheetEn\(((?:[^()]|\([^()]*\))*)\)\s*/?>")
_IF_ELSE_RE = re.compile(r"<If\([^<>]*\)>(.*?)<Else\s*/?>(.*?)</If>", re.S)
_IF_OPEN_RE = re.compile(r"<If\([^<>]*\)>")
_IF_CLOSE_RE = re.compile(r"</If>")
_ELSE_SELF_RE = re.compile(r"<Else\s*/?>")
_SWITCH_RE = re.compile(r"<Switch\([^<>]*\)>(.*?)</Switch>", re.S)
_CASE_RE = re.compile(r"<Case\([^<>]*\)>(.*?)</Case>", re.S)
_SPLIT_RE = re.compile(r"<Split\(((?:[^()]|\([^()]*\))*)\)\s*/?>")
_UI_FG_RE = re.compile(r"<UIForeground>.*?</UIForeground>", re.S)
_UI_GLOW_RE = re.compile(r"<UIGlow>.*?</UIGlow>", re.S)
_ANY_TAG_RE = re.compile(r"<[^<>]{0,200}>")

# 运行时参数：ObjectParameter(1) / PlayerParameter(52) / IntegerParameter(1) / TopLevelParameter(222) / Time(IntegerParameter(1))
_RT_PARAM_RE = re.compile(
    r"(?:ObjectParameter|PlayerParameter|IntegerParameter|StringParameter|TopLevelParameter)\s*\(\s*\d+\s*\)"
)
_TIME_RE = re.compile(r"Time\s*\([^()]*(?:\([^()]*\)[^()]*)*\)")

# 游戏内部表名 -> 实际 CSV 名（虚拟表映射）
_SHEET_ALIAS = {
    "ItemMP": "Item",     # 带潜质/强化标记的物品，名字同 Item
    "ItemHQ": "Item",     # HQ 物品
    "EObj": "EObjName",   # EObj 自身没有名称列，名字在 EObjName（主键即 EObj id）
}

class SheetResolver:
    """按 <Sheet(SheetName, rowId, field)> 去解包 CSV 里查显示名。"""

    def __init__(self, lang_root: str):
        # lang_root 是 .../en 或 .../chs（csv 表在这一层）
        self.lang_root = lang_root
        self._cache = {}

    def _col(self, fname: str, field: int):
        """取 fname.csv 的 field+1 列（CSV 第 0 列是 key），返回 {id: value}。"""
        k = (fname, field)
        if k in self._cache:
            return self._cache[k]
        path = os.path.join(self.lang_root, fname + ".csv")
        mapping = None
        if os.path.exists(path):
            try:
                with io.open(path, encoding="utf-8-sig", newline="") as f:
                    rr = csv.reader(f)
                    next(rr)
                    h = next(rr)
                    next(rr)
                    idx = field + 1
                    mapping = {}
                    if idx < len(h):
                        for row in rr:
                            if len(row) > idx and row[idx]:
                                mapping[row[0]] = row[idx]
            except Exception:
                mapping = None
        self._cache[k] = mapping
        return mapping

    def resolve(self, sheet: str, row_id: str, field: int = 0):
        fname = _SHEET_ALIAS.get(sheet, sheet)
        m = self._col(fname, field)
        if not m:
            return None
        v = m.get(str(row_id).strip())
        if v:
            return v
        # 回退：同名表的第 1 列（field=0 的默认显示列）
        if field != 0:
            m0 = self._col(fname, 0)
            if m0:
                return m0.get(str(row_id).strip())
        return None

def _expand_sheet(text: str, resolver: SheetResolver, placeholder: str = "…") -> str:
    def repl(m):
        parts = [p.strip() for p in m.group(1).split(",")]
        if len(parts) < 2:
            return placeholder
        sheet = parts[0]
        row = parts[1]
        field = 0
        if len(parts) > 2:
            try:
                field = int(parts[2])
            except ValueError:
                field = 0
        if not row.strip().lstrip("　").isdigit():
            return placeholder          # 行号是运行时参数（PlayerParameter 等），静态解不了
        name = resolver.resolve(sheet, row, field)
        return name if name else placeholder
    return _SHEET_RE.sub(repl, text)

_SHEET_PLURAL_SHEETS = {"Item", "ItemMP", "ItemHQ", "EventItem"}

def _expand_sheet_en(text: str, resolver: SheetResolver, placeholder: str = "…") -> str:
    """<SheetEn(sheet, grammar, rowId, singular|plural, ?)>：英文侧专用的表引用。

    实测：5 个参数时第 4 个为 2 表示取 Plural 列，1 取 Singular；
    多数 rowId 是 IntegerParameter(...)（任务变量），静态解不了就占位。
    """

    def repl(m):
        parts = [p.strip() for p in m.group(1).split(",")]
        if len(parts) < 3:
            return placeholder
        sheet = parts[0]
        row = parts[2] if len(parts) >= 4 else parts[1]
        plural = len(parts) >= 4 and parts[3] == "2"
        if not row.replace("　", "").isdigit():
            return placeholder
        name = None
        if plural and sheet in _SHEET_PLURAL_SHEETS:
            name = resolver.resolve(sheet, row, 2)   # field 2 -> 第 3 列 Plural
        if not name:
            name = resolver.resolve(sheet, row, 0)
        return name if name else placeholder

    return _SHEET_EN_RE.sub(repl, text)

def _select_if(text: str) -> str:
    for _ in range(6):
        new = _IF_ELSE_RE.sub(lambda m: m.group(1), text)   # 取 then 分支
        if new == text:
            break
        text = new
    text = _IF_OPEN_RE.sub("", text)
    text = _ELSE_SELF_RE.sub("", text)
    text = _IF_CLOSE_RE.sub("", text)
    return text

def _select_switch(text: str) -> str:
    def repl(m):
        body = m.group(1)
        cm = _CASE_RE.search(body)
        return cm.group(1) if cm else ""
    for _ in range(3):
        new = _SWITCH_RE.sub(repl, text)
        if new == text:
            break
        text = new
    return text

def _select_split(text: str) -> str:
    """<Split(X, ,1)/>：取第 1 段内容（实际就是 X）。"""
    def repl(m):
        return m.group(1).split(",")[0].strip()
    for _ in range(6):
        new = _SPLIT_RE.sub(repl, text)
        if new == text:
            break
        text = new
    return text

def render_text(text: str, resolver: SheetResolver | None = None,
                placeholder: str = "…") -> str:
    """把解包原文渲染成可读文本（去标记 / 展开引用 / 消条件分支）。"""
    if not text:
        return ""
    if resolver is not None:
        text = _expand_sheet(text, resolver, placeholder)
        text = _expand_sheet_en(text, resolver, placeholder)
    text = _UI_FG_RE.sub("", text)
    text = _UI_GLOW_RE.sub("", text)
    text = _select_if(text)
    text = _select_switch(text)
    text = _ANY_TAG_RE.sub("", text)
    text = _RT_PARAM_RE.sub(placeholder, text)
    text = _TIME_RE.sub(placeholder, text)
    text = _select_split(text)
    text = _ANY_TAG_RE.sub("", text)
    text = text.replace("\u3000", " ")
    text = re.sub(r"[ \t]+", " ", text)
    text = re.sub(r"\n\s*\n+", "\n", text)
    return text.strip()

# --------------------------------------------------------------------------
# 读 CSV
# --------------------------------------------------------------------------
def _read_default_talk_pair(en_path: str, chs_path: str):
    """DefaultTalk.csv 专用：row[0] 是主键，末尾 3 列是 Text[0..2]。"""
    def _load(path):
        rows = []
        with io.open(path, encoding="utf-8-sig", newline="") as f:
            rr = csv.reader(f)
            try:
                next(rr)  # key,0,1...
                next(rr)  # #
                next(rr)  # int32,...
            except StopIteration:
                return rows
            for row in rr:
                if len(row) < 4:
                    continue
                key = row[0].strip()
                texts = row[-3:] if len(row) >= 3 else []
                rows.append((key, texts))
        return rows

    en_rows = _load(en_path)
    zh_map = dict(_load(chs_path))

    for key, en_texts in en_rows:
        zh_texts = zh_map.get(key)
        if not zh_texts:
            continue
        for i in range(min(len(en_texts), len(zh_texts))):
            e = (en_texts[i] or "").strip()
            z = (zh_texts[i] or "").strip()
            if e in ("", "0", "未使用") or e.lower() == "unused":
                continue
            if z in ("", "0", "未使用"):
                continue
            # 用 key_i 区分同一 NPC 的第 0/1/2 段对话
            yield f"{key}_{i}", e, z

def _read_file_rows(path: str):
    """返回 [(key, text), ...]，跳过 'key,0,1' / '#,,' / 'int32,str,str' 三行。"""
    out = []
    with io.open(path, encoding="utf-8", newline="") as f:
        rr = csv.reader(f)
        try:
            next(rr); next(rr); next(rr)
        except StopIteration:
            return out
        for row in rr:
            if len(row) >= 3 and row[1]:
                out.append((row[1], row[2]))
    return out

def _iter_pairs(pairs):
    for en_item, chs_item in pairs:
        # 单文件（DefaultTalk.csv）
        if os.path.isfile(en_item):
            if not os.path.isfile(chs_item):
                continue
            fn = os.path.basename(en_item).lower()
            if fn == "defaulttalk.csv":
                yield from _read_default_talk_pair(en_item, chs_item)
            else:
                en_rows = _read_file_rows(en_item)
                zh_rows = dict(_read_file_rows(chs_item))
                for key, e in en_rows:
                    z = zh_rows.get(key)
                    if z is not None:
                        yield key, e, z
            continue

        # 目录：os.walk 同时兼容 raid/*.csv 和 quest/sub/*.csv
        for dirpath, _dirs, files in os.walk(en_item):
            for fn in files:
                if not fn.lower().endswith(".csv"):
                    continue

                rel = os.path.relpath(os.path.join(dirpath, fn), en_item)
                en_path = os.path.join(dirpath, fn)
                chs_path = os.path.join(chs_item, rel)
                if not os.path.exists(chs_path):
                    continue

                if fn.lower() == "defaulttalk.csv":
                    yield from _read_default_talk_pair(en_path, chs_path)
                    continue

                en_rows = _read_file_rows(en_path)
                zh_rows = dict(_read_file_rows(chs_path))
                for key, e in en_rows:
                    z = zh_rows.get(key)
                    if z is not None:
                        yield key, e, z
                        
# --------------------------------------------------------------------------
# 建索引（纯内存）
# --------------------------------------------------------------------------

def _vote_put(table: dict, key, zh: str):
    v = table.get(key)
    if v is None:
        table[key] = zh
    elif isinstance(v, str):
        if v != zh:
            table[key] = {v: 1, zh: 1}
    else:
        v[zh] = v.get(zh, 0) + 1

def _vote_finalize(table: dict):
    for k, v in list(table.items()):
        if isinstance(v, dict):
            cands = list(v.items())
            shortest = min(cands, key=lambda kv: (len(kv[0]), -kv[1], kv[0]))[0]
            longest = max(cands, key=lambda kv: (len(kv[0]), kv[1], kv[0]))[0]
            ls, ll = len(shortest), len(longest)
            # 护栏：只有最长/最短译文长度差 ≤ 30% 时才取最短；否则回退众数（并列取较长）
            if ll == 0 or (ll - ls) / ll <= 0.30:
                table[k] = shortest
            else:
                table[k] = max(cands, key=lambda kv: (kv[1], len(kv[0]), kv[0]))[0]

def build_model(pairs, *, kinds=None, min_len: int = 1):
    """pairs = [(en_dir, chs_dir), ...]，从 CSV 构建内存索引。"""
    entries = []      # [(zh_display, key, kind)]
    norms = []        # [归一化英文（已展开标记）]
    exact = {}
    loose = {}
    kind_set = set(kinds) if kinds else None

    # 两张 Sheet 解析器：en 用 en 的法、chs 用 chs 的表
    res_en = SheetResolver(os.path.dirname(os.path.abspath(pairs[0][0])))
    res_chs = SheetResolver(os.path.dirname(os.path.abspath(pairs[0][1])))

    for key, e, z in _iter_pairs(pairs):
        e = e.strip()
        z = z.strip()
        if not e or not z:
            continue
        kd = kind_of(key)
        if kind_set and kd not in kind_set:
            continue

        en_text = render_text(e, res_en, "…")
        zh_text = render_text(z, res_chs, "…")
        if len(en_text) < min_len:
            continue
        n = norm_text(en_text)
        if not n:
            continue

        idx = len(entries)
        entries.append((zh_text, key, kd))
        norms.append(n)
        _vote_put(exact, n, zh_text)
        lk = loose_key(n)
        if lk:
            _vote_put(loose, lk, zh_text)

    exact_idx = {}
    for i, n in enumerate(norms):
        exact_idx.setdefault(n, i)
    _vote_finalize(exact)
    for i, n in enumerate(norms):
        zh = exact.get(n)
        if zh is not None:
            entries[i] = (zh, entries[i][1], entries[i][2])

    loose_idx = {}
    for i, n in enumerate(norms):
        lk = loose_key(n)
        if lk:
            loose_idx.setdefault(lk, i)
    _vote_finalize(loose)
    for i, n in enumerate(norms):
        lk = loose_key(n)
        zh = loose.get(lk) if lk else None
        if zh is not None:
            entries[i] = (zh, entries[i][1], entries[i][2])

    word_idx = {}
    for i, n in enumerate(norms):
        for t in set(_WORD_RE.findall(n)):
            word_idx.setdefault(t, array("I")).append(i)

    return {"entries": entries, "norms": norms,
            "exact": exact_idx, "loose": loose_idx, "word_idx": word_idx}

# --------------------------------------------------------------------------
# 查询
# --------------------------------------------------------------------------

class QuestTranslator:
    def __init__(self, model):
        self.entries = model["entries"]
        self.norms = model["norms"]
        self.exact = model["exact"]
        self.loose = model["loose"]
        self.word_idx = model["word_idx"]

    @classmethod
    def from_csv(cls, en_dirs, chs_dirs, *, kinds=None):
        if isinstance(en_dirs, str):
            pairs = [(en_dirs, chs_dirs)]
        else:
            pairs = list(zip(en_dirs, chs_dirs))
        return cls(build_model(pairs, kinds=kinds))

    def _hit(self, idx: int, score: float, method: str):
        zh, key, kind = self.entries[idx]
        return {"zh": zh, "score": score, "method": method, "key": key, "kind": kind}

    @staticmethod
    def _miss():
        """未命中兜底：zh 返回空字符串（屏幕不覆盖，保留原英文）。"""
        return {"zh": "", "score": 0.0, "method": "none", "key": None, "kind": None}

    def _candidates(self, q: str, limit: int = 80):
        toks = [t for t in set(_WORD_RE.findall(q)) if t in self.word_idx]
        if not toks:
            return []
        toks.sort(key=lambda t: len(self.word_idx[t]))
        cand = Counter()
        for t in toks[:4]:
            for i in self.word_idx[t]:
                cand[i] += 1
        need = max(1, len(toks) // 5)
        picked = [i for i, c in cand.most_common() if c >= need]
        if not picked:
            picked = [i for i, _ in cand.most_common(limit)]
        return picked[:limit]

    def _fuzzy(self, q: str, threshold: float):
        best = (0.0, None)
        best_part = (0.0, None)
        for i in self._candidates(q):
            sm = difflib.SequenceMatcher(None, q, self.norms[i])
            r = sm.ratio()
            if r > best[0]:
                best = (r, i)
                if r >= 0.995:
                    break
            if len(q) >= 15 and len(self.norms[i]) <= len(q) * 4:
                matched = sum(b.size for b in sm.get_matching_blocks())
                p = matched / len(q)
                if p > best_part[0]:
                    best_part = (p, i)
        if best[0] >= threshold:
            return self._hit(best[1], round(best[0], 4), "fuzzy")
        if best_part[0] >= 0.9 and best_part[1] is not None:
            return self._hit(best_part[1], round(best_part[0], 4), "fuzzy_partial")
        return None

    def translate(self, text: str, threshold: float = 0.82):
        q = norm_text(text or "")
        if not q:
            return self._miss()
        i = self.exact.get(q)
        if i is not None:
            return self._hit(i, 1.0, "exact")
        lk = loose_key(q)
        i = self.loose.get(lk) if lk else None
        if i is not None:
            return self._hit(i, 1.0, "exact_loose")
        r = self._fuzzy(q, threshold)
        return r if r is not None else self._miss()

# --------------------------------------------------------------------------
# OCR JSON 适配
# --------------------------------------------------------------------------

def _extract_text(item):
    if isinstance(item, str):
        return item
    if isinstance(item, dict):
        for k in ("text", "en", "english", "content", "line", "raw"):
            v = item.get(k)
            if isinstance(v, str) and v.strip():
                return v
        if isinstance(item.get("lines"), list):
            return " ".join(str(x) for x in item["lines"])
    return None

def iter_ocr_items(data):
    if isinstance(data, dict):
        for k in ("items", "results", "blocks", "lines", "texts", "data", "regions"):
            v = data.get(k)
            if isinstance(v, list):
                data = v
                break
        else:
            data = [data]
    if isinstance(data, list):
        for it in data:
            yield it, _extract_text(it)

# --------------------------------------------------------------------------
# CLI
# --------------------------------------------------------------------------
ALL_TEXT_DIRS = [
    "content",
    "custom",
    "cut_scene",
    "dungeon",
    "guild_order",
    "leve",
    "opening",
    "quest",
    "raid",
    "shop",
    "story",
    "system",
    "transport",
    "warp",
]

def _build_pairs(en_root: str, chs_root: str, no_cutscene: bool):
    pairs = []
    for d in ALL_TEXT_DIRS:
        if no_cutscene and d == "cut_scene":
            continue
        en_dir = os.path.join(en_root, d)
        chs_dir = os.path.join(chs_root, d)
        if os.path.isdir(en_dir) and os.path.isdir(chs_dir):
            pairs.append((en_dir, chs_dir))
    # 根目录下的 NPC 普通对话表，csv结构特殊
    en_dt = os.path.join(en_root, "DefaultTalk.csv")
    chs_dt = os.path.join(chs_root, "DefaultTalk.csv")
    if os.path.exists(en_dt) and os.path.exists(chs_dt):
        pairs.append((en_dt, chs_dt))

    return pairs

    return pairs

def _print_selftest(t: QuestTranslator):
    print("selftest: entries", len(t.entries))
    probes = [
        ("exact", "Athelyna wishes you to reaffirm your desire to join the Archers' Guild."),
        ("noise", "ATHELYNA WISHES YOU TO REAFFIRM YOUR DESIRE\nTO JOIN THE ARCHERS GUILD"),
        ("typo", "Athelyna wishes you to reaffirm your desire to join the Archers' Guildd."),
        ("none", "This sentence is definitely not in the game data at all."),
    ]
    for name, q in probes:
        print(f"{name:5s}:", t.translate(q))

def main(argv=None):
    ap = argparse.ArgumentParser(description="FFXIV quest EN->ZH translator")
    base = os.path.dirname(os.path.abspath(__file__))
    ap.add_argument("--en-root", default=os.path.join(base, "ffxiv-datamining-mixed-master", "en"))
    ap.add_argument("--chs-root", default=os.path.join(base, "ffxiv-datamining-mixed-master", "chs"))
    ap.add_argument("--kinds", default="")
    ap.add_argument("--no-cutscene", action="store_true")
    ap.add_argument("--threshold", type=float, default=0.82)
    sub = ap.add_subparsers(dest="cmd", required=True)

    q = sub.add_parser("query")
    q.add_argument("text")

    tr = sub.add_parser("translate")
    tr.add_argument("-i", "--input", required=True)
    tr.add_argument("-o", "--output", required=True)

    sub.add_parser("selftest")

    args = ap.parse_args(argv)
    kinds = set(x.strip() for x in args.kinds.split(",") if x.strip()) or None

    print("loading csv ...", file=sys.stderr)
    pairs = _build_pairs(args.en_root, args.chs_root, args.no_cutscene)
    t = QuestTranslator.from_csv([p[0] for p in pairs], [p[1] for p in pairs], kinds=kinds)
    print("entries:", len(t.entries), file=sys.stderr)

    if args.cmd == "query":
        print(json.dumps(t.translate(args.text, threshold=args.threshold), ensure_ascii=False, indent=2))
        return 0

    if args.cmd == "translate":
        data = json.load(io.open(args.input, encoding="utf-8"))
        out = []
        for item, text in iter_ocr_items(data):
            res = t.translate(text or "", threshold=args.threshold)
            rec = {"text": text}
            rec.update(res)
            if isinstance(item, dict):
                rec["source"] = item
            out.append(rec)
        json.dump({"results": out}, io.open(args.output, "w", encoding="utf-8"),
                  ensure_ascii=False, indent=2)
        print("wrote", args.output, "items", len(out))
        return 0

    if args.cmd == "selftest":
        _print_selftest(t)
        return 0

    return 1

if __name__ == "__main__":
    sys.exit(main())