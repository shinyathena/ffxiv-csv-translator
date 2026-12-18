# -*- coding: utf-8 -*-
"""ff14_translate_server.py — 把 ff14_quest_translate 包成 OpenAI 兼容的本地 HTTP API。

启动:
    python ff14_translate_server.py --port 8000

在软件的“自定义 API / Custom API”里填:
    Base URL : http://127.0.0.1:8000/v1
    Model    : ff14-quest-zh
    API Key  : 随便填（服务端不校验）

端点:
    GET  /v1/models              模型列表
    POST /v1/chat/completions    OpenAI chat/completions（stream=false/true 都支持）
    POST /v1/completions         legacy text completion（顺带兼容）
    GET  /health                 健康检查

响应严格按 OpenAI chat.completion 结构:
    {id, object, created, model, choices:[{index, message:{role, content}, finish_reason}], usage}
content 即中文译文；未命中时 content == ""（屏幕不覆盖，保留英文）。
"""

import argparse
import json
import os
import sys
import time
import uuid
import re
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

BASE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, BASE)

from ff14_quest_translate import QuestTranslator, _build_pairs  # noqa: E402

DEFAULT_MODEL = "ff14-quest-zh"

def _now():
    return int(time.time())

def _chat_content(messages):
    """取所有 role=user 的 content 拼起来（支持字符串或 OpenAI content 数组）。"""
    parts = []
    for m in messages or []:
        if not isinstance(m, dict) or m.get("role") != "user":
            continue
        c = m.get("content")
        if isinstance(c, str):
            parts.append(c)
        elif isinstance(c, list):
            for it in c:
                if isinstance(it, dict) and it.get("type") in (None, "text"):
                    t = it.get("text")
                    if isinstance(t, str):
                        parts.append(t)
    return "\n".join(x for x in parts if x).strip()

def _usage(text_in, text_out):
    # 粗略 token 估算，只为满足 OpenAI 响应结构
    pt = max(1, len(text_in.split())) if text_in else 0
    ct = max(0, len(text_out.split())) if text_out else 0
    return {"prompt_tokens": pt, "completion_tokens": ct, "total_tokens": pt + ct}

def _collect_all_content(messages):
    parts = []
    for m in messages or []:
        if not isinstance(m, dict):
            continue
        c = m.get("content")
        if isinstance(c, str):
            parts.append(c)
        elif isinstance(c, list):
            for it in c:
                if isinstance(it, dict) and isinstance(it.get("text"), str):
                    parts.append(it["text"])
    return "\n".join(x for x in parts if x)

def _extract_input_json(messages):
    """提取 'Here is the input JSON:' 后面的真实输入 JSON，跳过提示词模板。"""
    text = _collect_all_content(messages)

    # 1. 优先定位固定标记之后的内容
    marker = "Here is the input JSON:"
    pos = text.rfind(marker)
    search_text = text[pos + len(marker):].strip() if pos != -1 else text

    dec = json.JSONDecoder(strict=False)

    def _valid(obj):
        if not isinstance(obj, dict):
            return False
        blocks = obj.get("text_blocks")
        if not isinstance(blocks, list) or not blocks:
            return False
        for b in blocks:
            if not isinstance(b, dict):
                return False
            bid = str(b.get("id", ""))
            txt = str(b.get("text", ""))
            # 跳过提示词里的格式模板
            if bid == "<same id>" or "<translation>" in txt:
                return False
        return True

    # 2. 从标记后第一个 { 开始解析
    idx = search_text.find("{")
    if idx != -1:
        try:
            obj, _ = dec.raw_decode(search_text[idx:])
            if _valid(obj):
                return obj
            else:
                sys.stderr.write("EXTRACT_JSON_INVALID_OBJ: %r\n" % (obj,))
                sys.stderr.flush()
        except Exception as e:
            sys.stderr.write("EXTRACT_JSON_ERROR(target): %r\n" % e)
            sys.stderr.write("TARGET_HEAD: %s\n" % search_text[idx:idx + 500].replace("\n", "\\n"))
            sys.stderr.flush()

    # 3. 兜底：全文中找含 "text_blocks" 的对象，从后往前试
    for m in reversed(list(re.finditer(r'\{[^{}]*"text_blocks"\s*:', text))):
        try:
            obj, _ = dec.raw_decode(text[m.start():])
            if _valid(obj):
                return obj
        except Exception:
            pass

    # 4. 最后兜底：从最后一个 { 开始尝试
    last = text.rfind("{")
    if last != -1:
        try:
            obj, _ = dec.raw_decode(text[last:])
            if _valid(obj):
                return obj
        except Exception as e:
            sys.stderr.write("EXTRACT_JSON_ERROR(fallback): %r\n" % e)
            sys.stderr.flush()
    return None

def _clean_ocr_text(s: str) -> str:
    """把 OCR 换行替换成空格，并折叠空白。"""
    s = (s or "").replace("\r\n", " ").replace("\n", " ").replace("\r", " ")
    s = re.sub(r"\s+", " ", s)
    return s.strip()

def _translate_block_text(tr, raw_text):
    """处理 ##|||## 分隔符，逐段查 CSV。"""
    clean = _clean_ocr_text(raw_text)
    pieces = clean.split("##|||##")
    out = []

    for p in pieces:
        p = _clean_ocr_text(p)
        res = tr.translate(p)
        zh = (res.get("zh") or "").strip()

        sys.stderr.write(
            "MATCH method=%s score=%s kind=%s key=%s text=%s\n"
            % (res.get("method"), res.get("score"), res.get("kind"),
               res.get("key"), p[:100])
        )
        sys.stderr.flush()

        # 调试阶段：未命中先返回原文，方便确认是“没匹配”还是“匹配后为空”
        # 正式使用若想未命中不覆盖屏幕，可改成 out.append(zh)
        out.append(zh if zh else p)

    return "##|||##".join(out)

class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "ff14-translate-api/1.0"

    # ---------- low level ----------
    def log_message(self, fmt, *args):
        sys.stderr.write("[%s] %s\n" % (time.strftime("%H:%M:%S"), fmt % args))

    def _send(self, obj, code=200, headers=None):
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        for k, v in (headers or {}).items():
            self.send_header(k, str(v))
        self.end_headers()
        self.wfile.write(body)

    def _err(self, code, msg, typ="invalid_request_error"):
        self._send({"error": {"message": msg, "type": typ, "param": None, "code": None}}, code)

    def _translate(self, query):
        if not query:
            return "", {"method": "none", "score": 0.0, "key": None, "kind": None}
        r = self.server.tr.translate(query)
        return (r["zh"] or ""), r

    def _read_body(self):
        te = (self.headers.get("Transfer-Encoding") or "").lower()
        if "chunked" in te:
            chunks = []
            while True:
                line = self.rfile.readline().strip()
                if not line:
                    break
                size = int(line.split(b";")[0], 16)
                if size == 0:
                    self.rfile.readline()
                    break
                chunks.append(self.rfile.read(size))
                self.rfile.read(2)
            return b"".join(chunks)
        n = int(self.headers.get("Content-Length") or 0)
        return self.rfile.read(n) if n > 0 else b"{}"

    # ---------- routes ----------
    def do_GET(self):
        p = (self.path.split("?", 1)[0].rstrip("/") or "/")
        if p in ("/v1/models", "/models"):
            self._send({"object": "list", "data": [{
                "id": self.server.model_id, "object": "model",
                "created": self.server.started, "owned_by": "ff14-translate"}]})
        elif p in ("/", "/health"):
            self._send({"status": "ok", "model": self.server.model_id,
                        "entries": len(self.server.tr.entries),
                        "uptime": _now() - self.server.started})
        else:
            self._err(404, "not found: " + p, "not_found_error")

    def do_POST(self):
        p = self.path.split("?", 1)[0].rstrip("/")
        if p not in ("/v1/chat/completions", "/chat/completions",
                     "/v1/completions", "/completions"):
            return self._err(404, "not found: " + p, "not_found_error")
        try:
            raw = self._read_body()
            req = json.loads(raw.decode("utf-8"))     
            if not isinstance(req, dict):
                raise ValueError("body must be a JSON object")
        except Exception as e:  # noqa: BLE001
            return self._err(400, "invalid json: %s" % e)

        if p.endswith("/chat/completions"):
            return self._chat(req)
        return self._completion(req)

    # ---------- /v1/chat/completions ----------
    def _chat(self, req):
        model = req.get("model") or self.server.model_id
        messages = req.get("messages") or []

        obj = _extract_input_json(messages)

        if obj is not None:
            out_blocks = []
            for blk in obj.get("text_blocks", []):
                bid = str(blk.get("id", ""))
                raw_text = blk.get("text", "")
                zh = _translate_block_text(self.server.tr, raw_text)
                out_blocks.append({"id": bid, "text": zh})

            content = json.dumps(
                {"text_blocks": out_blocks},
                ensure_ascii=False
            )
        else:
            # 解析失败时返回空，避免把提示词原样显示到屏幕上
            sys.stderr.write("WARN: failed to extract input JSON from messages\n")
            sys.stderr.flush()
            content = ""

        cid = "chatcmpl-" + uuid.uuid4().hex
        created = _now()

        if req.get("stream"):
            return self._chat_stream(cid, created, model, content)

        resp = {
            "id": cid,
            "object": "chat.completion",
            "created": created,
            "model": model,
            "choices": [{
                "index": 0,
                "message": {"role": "assistant", "content": content},
                "finish_reason": "stop",
            }],
            "usage": _usage("", content),
        }
        self._send(resp)

    def _chat_stream(self, cid, created, model, zh):
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Connection", "close")
        self.end_headers()
        self.close_connection = True

        def push(delta, finish=None):
            d = {"id": cid, "object": "chat.completion.chunk", "created": created,
                 "model": model,
                 "choices": [{"index": 0, "delta": delta, "finish_reason": finish}]}
            self.wfile.write(("data: " + json.dumps(d, ensure_ascii=False) + "\n\n").encode("utf-8"))

        push({"role": "assistant", "content": ""})
        if zh:
            push({"content": zh})
        push({}, "stop")
        self.wfile.write(b"data: [DONE]\n\n")
        self.wfile.flush()

    # ---------- /v1/completions (legacy) ----------
    def _completion(self, req):
        prompt = req.get("prompt")
        if isinstance(prompt, list):
            prompt = prompt[0] if prompt else ""
        query = str(prompt or "").strip()
        zh, meta = self._translate(query)
        resp = {
            "id": "cmpl-" + uuid.uuid4().hex,
            "object": "text_completion",
            "created": _now(),
            "model": req.get("model") or self.server.model_id,
            "choices": [{"text": zh, "index": 0, "logprobs": None, "finish_reason": "stop"}],
            "usage": _usage(query, zh),
        }
        self._send(resp, headers={"X-FF14-Method": str(meta.get("method") or "")})

class Server(ThreadingHTTPServer):
    daemon_threads = True

def make_server(host, port, tr, model_id=DEFAULT_MODEL):
    httpd = Server((host, port), Handler)
    httpd.tr = tr
    httpd.model_id = model_id
    httpd.started = _now()
    return httpd

def load_translator(en_root, chs_root, no_cutscene=False, kinds=None):
    pairs = _build_pairs(en_root, chs_root, no_cutscene)
    return QuestTranslator.from_csv([p[0] for p in pairs], [p[1] for p in pairs], kinds=kinds)

def main(argv=None):
    ap = argparse.ArgumentParser(description="OpenAI-compatible local API for FFXIV translator")
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=8000)
    ap.add_argument("--model", default=DEFAULT_MODEL)
    ap.add_argument("--en-root", default=os.path.join(BASE, "ffxiv-datamining-mixed-master", "en"))
    ap.add_argument("--chs-root", default=os.path.join(BASE, "ffxiv-datamining-mixed-master", "chs"))
    ap.add_argument("--no-cutscene", action="store_true")
    ap.add_argument("--kinds", default="")
    args = ap.parse_args(argv)

    kinds = set(x.strip() for x in args.kinds.split(",") if x.strip()) or None

    print("loading csv index ...", file=sys.stderr)
    t0 = time.time()
    tr = load_translator(args.en_root, args.chs_root, args.no_cutscene, kinds)
    print("entries %d  load %.1fs" % (len(tr.entries), time.time() - t0), file=sys.stderr)

    httpd = make_server(args.host, args.port, tr, args.model)
    print("OpenAI-compatible API listening:  http://%s:%d/v1   model=%s"
          % (args.host, args.port, args.model), file=sys.stderr)
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        httpd.server_close()

if __name__ == "__main__":
    main()