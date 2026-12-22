"""把消息正文直接送进 ComfyUI 出图：存工作流、注入提示词、提交 /prompt。

工作流一律用 ComfyUI 的「导出 API」格式（顶层是 节点id -> {class_type, inputs}）。
浏览器里「保存」出来的那种带 nodes/links 数组的格式不能直接提交，这里会明确报错提示。
"""

import json
import mimetypes
import os
import random
import re
import sqlite3
import time
import urllib.error
import urllib.parse
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
WORK = os.path.join(os.path.dirname(HERE), "work")
STORE = os.path.join(WORK, "comfy")
DEFAULT_SERVER = "http://127.0.0.1:8188"
# 常见的提示词节点类型；命中第一个就作为默认注入点
TEXT_TYPES = ("CLIPTextEncode", "TextEncodeQwenImageEditPlus", "StringLiteral", "PromptNode")
KNOB_LABELS = {"steps": "步数", "cfg": "CFG", "resolution": "画幅"}
JOBS_MAX = 10
MAX_IMAGE_BYTES = 60 << 20


def _schema_file():
    return os.path.join(STORE, "object_schema.json")


def _jobs_file():
    return os.path.join(STORE, "jobs.json")


def ensure_schema(conn):
    os.makedirs(STORE, exist_ok=True)
    conn.executescript("""
    create table if not exists comfy_wf(
        id integer primary key autoincrement,
        name text not null,
        file text not null,
        prompt_node text not null default '',
        note text not null default '',
        added integer not null default 0);
    """)
    conn.commit()


def slug(name):
    keep = re.sub(r"[^0-9A-Za-z._-]+", "_", name or "").strip("_")
    return (keep or "workflow")[:60]


def parse_graph(source):
    """接受文件路径或 JSON 文本，返回 API 格式的图。"""
    source = (source or "").strip()
    if not source:
        raise ValueError("没给工作流内容：填文件路径或直接粘 JSON")
    if os.path.exists(source):
        with open(source, encoding="utf-8-sig") as handle:
            text = handle.read()
    elif source.lstrip()[:1] in "{[":
        text = source
    else:
        raise ValueError(f"这个路径不存在：{source}（也可以直接把 JSON 粘进来）")
    data = json.loads(text)
    if not isinstance(data, dict):
        raise ValueError("工作流不是 JSON 对象")
    if "nodes" in data and isinstance(data.get("nodes"), list):
        raise ValueError("这是浏览器「保存」格式，请在 ComfyUI 里用「导出 API」重新导出")
    nodes = {k: v for k, v in data.items() if isinstance(v, dict) and v.get("class_type")}
    if not nodes:
        raise ValueError("没找到任何节点（需要 API 格式的工作流）")
    return nodes


def find_prompt_nodes(graph):
    """列出所有能直接填文本的节点：text/value 是字面量而不是连线。"""
    out = []
    for nid, node in graph.items():
        inputs = node.get("inputs") or {}
        for field in ("text", "value", "string"):
            val = inputs.get(field)
            if isinstance(val, str):
                out.append((nid, node.get("class_type", ""), field, val))
                break
    return out


def _is_int(v):
    return isinstance(v, int) and not isinstance(v, bool)


def _is_num(v):
    return isinstance(v, (int, float)) and not isinstance(v, bool)


def _linked_node(v):
    """API 格式里的连线是 ["上游节点id", 输出槽位]。"""
    if isinstance(v, list) and len(v) == 2 and isinstance(v[0], str):
        return v[0]
    return ""


def find_seed_knobs(graph):
    """采样器（有 steps+cfg 的节点）的种子在谁身上：字面量就在采样器自己，
    是连线就追到上游的 Seed 节点。返回 [{"nid","field","value"}]。"""
    out, seen = [], set()
    for nid, node in graph.items():
        ins = node.get("inputs") or {}
        if "steps" not in ins or not ("cfg" in ins or "seed" in ins or "noise_seed" in ins):
            continue
        for field in ("seed", "noise_seed"):
            if field not in ins:
                continue
            target, key, val = nid, field, ins[field]
            src = _linked_node(val)
            if src and src in graph:
                up = graph[src].get("inputs") or {}
                hit = next(((f, up[f]) for f in ("seed", "noise_seed", "value") if _is_int(up.get(f))), None)
                if not hit:
                    continue
                target, key, val = src, hit[0], hit[1]
            if not _is_int(val) or (target, key) in seen:
                continue
            seen.add((target, key))
            out.append({"nid": target, "field": key, "value": val})
    return out


def apply_seed(graph, seed=None):
    """定种子：传了 seed（非负整数）就写进去；没传就把 <0 的「随机」标记换成真随机数。
    ComfyUI 的随机化是前端做的，API 直接照抄 -1 会每次出同一张图。返回实际用的种子或 None。"""
    chosen = None
    if seed is not None:
        try:
            chosen = int(seed)
        except (TypeError, ValueError):
            chosen = None
        if chosen is not None and chosen < 0:
            chosen = None
    used = None
    for t in find_seed_knobs(graph):
        node = graph.get(t["nid"])
        if not node:
            continue
        if chosen is not None:
            node.setdefault("inputs", {})[t["field"]] = chosen
            used = chosen
        elif t["value"] < 0:
            rolled = random.randint(0, 2 ** 32 - 1)
            node.setdefault("inputs", {})[t["field"]] = rolled
            used = rolled
    return used


def knobs(graph, schema=None):
    """挑出值得给用户调的参数：种子、画幅（枚举）、步数、CFG、LoRA 权重。
    认不出就少给几个控件，不影响提交；新导入的工作流也走这套规则。"""
    schema = schema or {}
    out = []
    for s in find_seed_knobs(graph):
        out.append({"nid": s["nid"], "field": s["field"], "label": "种子",
                    "kind": "seed", "current": s["value"]})
    for nid, node in graph.items():
        ins = node.get("inputs") or {}
        ct = node.get("class_type", "")
        sch = schema.get(ct) or {}
        res = ins.get("resolution")
        if isinstance(res, str) and (sch.get("resolution") or {}).get("kind") == "enum":
            opts = [o for o in sch["resolution"].get("options") or [] if o]
            if res not in opts:
                opts.append(res)
            out.append({"nid": nid, "field": "resolution", "label": "画幅", "kind": "enum",
                        "options": opts, "current": res})
        for field in ("steps", "cfg"):
            val = ins.get(field)
            meta = sch.get(field) or {}
            if not _is_num(val) or meta.get("kind") not in ("int", "float"):
                continue
            item = {"nid": nid, "field": field, "label": KNOB_LABELS[field],
                    "kind": meta["kind"], "current": val}
            for k in ("min", "max"):
                if k in meta:
                    item[k] = meta[k]
            out.append(item)
        if "lora" in ct.lower():
            for field in ("strength_model", "strength"):
                val = ins.get(field)
                meta = sch.get(field) or {}
                if not _is_num(val) or meta.get("kind") not in ("int", "float"):
                    continue
                item = {"nid": nid, "field": field, "label": "LoRA权重",
                        "kind": meta["kind"], "current": val, "title": ct}
                for k in ("min", "max"):
                    if k in meta:
                        item[k] = meta[k]
                out.append(item)
                break
    return out


def _compact(node_info):
    """把 /object_info 单个节点的参数压成 {字段: {kind, options/default/min/max}}。"""
    out = {}
    inp = node_info.get("input") or {}
    for group in ("required", "optional"):
        for name, spec in (inp.get(group) or {}).items():
            if not isinstance(spec, (list, tuple)) or not spec:
                continue
            t = spec[0]
            meta = spec[1] if len(spec) > 1 and isinstance(spec[1], dict) else {}
            if isinstance(t, list):
                out[name] = {"kind": "enum", "options": [str(x) for x in t]}
            elif t == "COMBO":
                out[name] = {"kind": "enum", "options": [str(x) for x in (meta.get("options") or [])]}
            elif t in ("INT", "FLOAT"):
                item = {"kind": t.lower()}
                for k in ("default", "min", "max"):
                    if k in meta and isinstance(meta[k], (int, float)):
                        item[k] = meta[k]
                out[name] = item
            elif t == "BOOLEAN":
                out[name] = {"kind": "bool"}
            elif t == "STRING":
                out[name] = {"kind": "str"}
            else:
                out[name] = {"kind": "other"}
    return out


_SCHEMA_CACHE = {"path": "", "mtime": 0.0, "data": {}}


def load_schema():
    """最近一次 /object_info 落盘的紧凑参数表；还没取过 / 文件坏了就返回 {}。"""
    path = _schema_file()
    try:
        st = os.stat(path)
    except OSError:
        return {}
    if _SCHEMA_CACHE["path"] != path or _SCHEMA_CACHE["mtime"] != st.st_mtime:
        try:
            with open(path, encoding="utf-8") as handle:
                data = json.load(handle)
        except (OSError, ValueError):
            return {}
        _SCHEMA_CACHE.update(path=path, mtime=st.st_mtime,
                             data=data if isinstance(data, dict) else {})
    return _SCHEMA_CACHE["data"]


def _upstream_text_node(graph, start, found_ids, limit=6):
    """从 start 节点往上游追（最多 limit 跳），找第一个字面量文本节点。
    采样器的 positive 往往经过 LoRA/条件编辑等一串节点，才接到真正的文本编码器。"""
    queue = [(start, 0)]
    seen = set()
    while queue:
        nid, depth = queue.pop(0)
        if not nid or nid in seen or nid not in graph:
            continue
        seen.add(nid)
        if nid in found_ids:
            return nid
        if depth >= limit:
            continue
        for val in (graph[nid].get("inputs") or {}).values():
            src = _linked_node(val)
            if src:
                queue.append((src, depth + 1))
    return ""


def pick_prompt_node(graph):
    found = find_prompt_nodes(graph)
    if not found:
        return ""
    ids = {f[0] for f in found}
    for node in graph.values():
        ins = node.get("inputs") or {}
        if "positive" in ins and "negative" in ins:
            hit = _upstream_text_node(graph, _linked_node(ins["positive"]), ids)
            if hit:
                return str(hit)
    preferred = [f for f in found if f[1] in TEXT_TYPES]
    return str((preferred or found)[0][0])


def add_workflow(conn, source, name="", prompt_node="", note=""):
    ensure_schema(conn)
    graph = parse_graph(source)
    node = prompt_node or pick_prompt_node(graph)
    title = (name or "").strip()
    if not title:
        title = os.path.splitext(os.path.basename(source))[0] if os.path.exists(source) else "工作流"
    stamp = int(time.time())
    fname = f"{stamp}_{slug(title)}.json"
    with open(os.path.join(STORE, fname), "w", encoding="utf-8") as handle:
        json.dump(graph, handle, ensure_ascii=False)
    conn.execute("insert into comfy_wf(name,file,prompt_node,note,added) values(?,?,?,?,?)",
                 (title[:80], fname, str(node), (note or "")[:200], stamp))
    conn.commit()
    return conn.execute("select last_insert_rowid()").fetchone()[0]


def list_workflows(conn):
    ensure_schema(conn)
    rows = []
    schema = load_schema()
    cols = conn.execute("select id,name,file,prompt_node,note,added from comfy_wf order by id").fetchall()
    for rid, name, fname, node, note, added in (tuple(r) for r in cols):
        path = os.path.join(STORE, fname)
        found, kn = [], []
        if os.path.exists(path):
            try:
                graph = load_graph(fname)
                found = [(n, t, v[:40]) for n, t, _, v in find_prompt_nodes(graph)]
                kn = knobs(graph, schema)
            except (OSError, ValueError):
                found, kn = [], []
        rows.append({"id": rid, "name": name, "file": fname,
                     "prompt_node": node, "note": note or "", "added": added,
                     "exists": os.path.exists(path), "text_nodes": found, "knobs": kn})
    return rows


def load_graph(fname):
    with open(os.path.join(STORE, os.path.basename(fname)), encoding="utf-8") as handle:
        return json.load(handle)


def remove_workflow(conn, wf_id):
    ensure_schema(conn)
    row = conn.execute("select file from comfy_wf where id=?", (int(wf_id),)).fetchone()
    if not row:
        return False
    fname = tuple(row)[0]
    conn.execute("delete from comfy_wf where id=?", (int(wf_id),))
    conn.commit()
    path = os.path.join(STORE, fname)
    if os.path.exists(path):
        os.remove(path)
    return True


def build_prompt(conn, wf_id, text, overrides=None, seed=None):
    """取出工作流，把消息正文写进提示词节点。overrides 形如 {"70": {"steps": 30}}。
    返回 (graph, 名称, 提示词节点, 实际种子)。"""
    row = conn.execute("select name,file,prompt_node from comfy_wf where id=?", (int(wf_id),)).fetchone()
    if not row:
        raise ValueError("工作流不存在")
    name, fname, node = tuple(row)
    graph = load_graph(fname)
    node = str(node or "")
    if node and node in graph:
        field = next((f for f in ("text", "value", "string")
                      if isinstance((graph[node].get("inputs") or {}).get(f), str)), "text")
        graph[node]["inputs"][field] = text
    elif text.strip():
        raise ValueError("这个工作流没有可填文本的节点，请先指定提示词节点")
    for nid, fields in (overrides or {}).items():
        if nid in graph and isinstance(fields, dict):
            graph[nid].setdefault("inputs", {}).update(fields)
    seed_used = apply_seed(graph, seed)
    return graph, name, node, seed_used


def _url(server, path):
    return server.rstrip("/") + path


def send(server, graph, client_id=""):
    body = {"prompt": graph}
    if client_id:
        body["client_id"] = client_id
    req = urllib.request.Request(
        _url(server, "/prompt"),
        data=json.dumps(body).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST")
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", errors="replace")
        try:
            info = json.loads(detail)
        except ValueError:
            raise RuntimeError(f"ComfyUI 返回 {exc.code}：{detail[:200]}") from None
        raise RuntimeError(f"ComfyUI 拒绝该工作流：{json.dumps(info, ensure_ascii=False)[:600]}") from None
    except urllib.error.URLError as exc:
        raise RuntimeError(f"连不上 {server}：{exc.reason}") from None


_OBJECT_CACHE = {"server": "", "ts": 0.0, "types": set()}
OBJECT_TTL = 600


def known_types(server):
    """这台 ComfyUI 不支持 /object_info/A,B 批量（返回空对象），只能取全量。
    全量有 18MB / 27 秒，所以缓存 10 分钟；顺手压一份参数表落盘，对话框离线也能认旋钮。"""
    now = time.time()
    if _OBJECT_CACHE["server"] == server and now - _OBJECT_CACHE["ts"] < OBJECT_TTL:
        return _OBJECT_CACHE["types"], ""
    try:
        with urllib.request.urlopen(_url(server, "/object_info"), timeout=60) as resp:
            full = json.loads(resp.read().decode("utf-8"))
        types = set(full.keys()) if isinstance(full, dict) else set()
        schema = {k: _compact(v) for k, v in full.items() if isinstance(v, dict)}
        try:
            os.makedirs(STORE, exist_ok=True)
            path = _schema_file()
            with open(path, "w", encoding="utf-8") as handle:
                json.dump(schema, handle, ensure_ascii=False)
            _SCHEMA_CACHE.update(path=path, mtime=os.stat(path).st_mtime, data=schema)
        except OSError:
            pass
    except Exception as exc:
        return None, (f"连不上 {server} 的 /object_info：{type(exc).__name__} {exc}"
                      "（ComfyUI 没开？地址改 work/config.json 的 comfy_server）")
    _OBJECT_CACHE.update(server=server, ts=now, types=types)
    return types, ""


def ping(server):
    """快速探活：/system_stats 毫秒级返回，不碰 /object_info 全量。"""
    t0 = time.time()
    try:
        with urllib.request.urlopen(_url(server, "/system_stats"), timeout=4) as resp:
            info = json.loads(resp.read().decode("utf-8"))
        ver = str(((info or {}).get("system") or {}).get("comfyui_version") or "")
        return {"online": True, "ms": int((time.time() - t0) * 1000), "version": ver[:24]}
    except Exception as exc:
        return {"online": False, "error": f"{type(exc).__name__}: {exc}"[:200]}


def remember_job(entry):
    """记一条出图提交历史（work/comfy/jobs.json，新的在前，最多 JOBS_MAX 条）。"""
    job = dict(entry)
    job.setdefault("ts", int(time.time()))
    rows = [j for j in list_jobs() if j.get("prompt_id") != job.get("prompt_id")]
    rows.insert(0, job)
    try:
        os.makedirs(STORE, exist_ok=True)
        path = _jobs_file()
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as handle:
            json.dump(rows[:JOBS_MAX], handle, ensure_ascii=False)
        os.replace(tmp, path)
    except OSError:
        pass
    return job


def list_jobs():
    try:
        with open(_jobs_file(), encoding="utf-8") as handle:
            rows = json.load(handle)
    except (OSError, ValueError):
        return []
    return ([r for r in rows if isinstance(r, dict)] if isinstance(rows, list) else [])[:JOBS_MAX]


def clear_jobs():
    try:
        os.remove(_jobs_file())
    except OSError:
        pass


def missing_nodes(server, graph):
    """只查节点清单，不提交、不出图。"""
    types, err = known_types(server)
    if types is None:
        return None, err
    needed = {n.get("class_type") for n in graph.values() if n.get("class_type")}
    return sorted(needed - types), ""


def _image_list(server, outputs):
    images = []
    for out in (outputs or {}).values():
        for img in out.get("images") or []:
            fn = img.get("filename") or ""
            if not fn:
                continue
            sf = img.get("subfolder") or ""
            tp = img.get("type") or "output"
            qs = urllib.parse.urlencode({"filename": fn, "subfolder": sf, "type": tp})
            images.append({"filename": fn, "subfolder": sf, "type": tp,
                           "url": _url(server, "/view?" + qs)})
    return images


def fetch_image(server, filename, subfolder="", kind="output"):
    """代取一张结果图，返回 (字节, Content-Type)。
    桌面壳页面是安全本地协议，不能直接加载 http 的 ComfyUI 图片，统一经本机路由转发。"""
    fn = (filename or "").strip()
    if not fn:
        raise ValueError("缺少 filename")
    if kind not in ("output", "temp"):
        raise ValueError("type 只能是 output 或 temp")
    qs = urllib.parse.urlencode({"filename": fn, "subfolder": subfolder or "", "type": kind})
    url = _url(server, "/view?" + qs)
    try:
        with urllib.request.urlopen(url, timeout=30) as resp:
            data = resp.read(MAX_IMAGE_BYTES + 1)
            ctype = str(resp.headers.get("Content-Type") or "").split(";")[0].strip().lower()
    except urllib.error.HTTPError as exc:
        raise RuntimeError(f"ComfyUI 返回 {exc.code}（图可能已被清理）") from None
    except urllib.error.URLError as exc:
        raise RuntimeError(f"连不上 {server}：{exc.reason}") from None
    if len(data) > MAX_IMAGE_BYTES:
        raise RuntimeError("图片太大（超过 60MB）")
    if not ctype.startswith("image/"):
        ctype = mimetypes.guess_type(fn)[0] or "application/octet-stream"
    return data, ctype


def _history_error(entry):
    status_obj = entry.get("status") or {}
    if status_obj.get("status_str") != "error":
        return ""
    for m in status_obj.get("messages") or []:
        if isinstance(m, list) and len(m) > 1 and m[0] == "execution_error":
            d = m[1] if isinstance(m[1], dict) else {}
            return str(d.get("exception_message") or d.get("exception_type") or "").strip()[:300]
    return "ComfyUI 执行出错"


def status(server, prompt_id):
    try:
        with urllib.request.urlopen(_url(server, "/history/" + urllib.parse.quote(prompt_id)),
                                    timeout=15) as resp:
            hist = json.loads(resp.read().decode("utf-8"))
        if prompt_id in hist:
            entry = hist[prompt_id] or {}
            outputs = entry.get("outputs") or {}
            images = _image_list(server, outputs)
            err = _history_error(entry)
            if err and not images:
                return {"state": "error", "error": err}
            return {"state": "done", "files": [i["filename"] for i in images], "images": images,
                    "error": err}
        with urllib.request.urlopen(_url(server, "/queue"), timeout=15) as resp:
            queue = json.loads(resp.read().decode("utf-8"))
        running = {i[1] for i in queue.get("queue_running") or []}
        pending = {i[1] for i in queue.get("queue_pending") or []}
        if prompt_id in running:
            return {"state": "running"}
        if prompt_id in pending:
            return {"state": "queued", "position": sorted(pending).index(prompt_id) + 1}
        return {"state": "unknown"}
    except Exception as exc:
        return {"state": "error", "error": f"{type(exc).__name__}: {exc}"}
