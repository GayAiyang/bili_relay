# -*- coding: utf-8 -*-
"""
B站直播自托管中继（纯标准库，无第三方依赖）

原理：
  1. 播放器把本服务的 /bili.m3u 当作订阅源，里面每个频道指向 /live/<房间号>.m3u8
  2. /live/<房间号>.m3u8：
       - 调 B站 getRoomPlayInfo（wbi 签名）拿到原生 HLS(m3u8) 地址
       - 把 m3u8 里所有切片/子播放列表 URL 改写成走本服务的 /proxy 中转
       - 返回标准 HLS，播放器无需关心 B站 Referer/签名
  3. /proxy?u=<上游URL>：
       - 携带 B站需要的 Referer/UA 去拉上游
       - 若上游是 m3u8 则继续改写内部 URL（支持多层嵌套），否则原样回传切片字节

优点：不依赖 ffmpeg，沙箱/CloudStudio 免装即可跑；播放器只认标准 HLS。
如需 FLV 房间（极少），可开启 FFMPEG 转码模式（见 FFMPEG_MODE）。
"""

import urllib.parse
import urllib.request
import json
import os
import re
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import bili_api  # 同目录下的 wbi 签名 + 播放地址解析模块

HOST = "0.0.0.0"
PORT = int(os.environ.get("PORT", "8000"))
ROOMS_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "rooms.txt")
# 静态兜底种子：真实 B站 房间号（从公开列表抓取，部署时随包携带，避免分区接口被限流时列表为空）
SEED_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "seed_rooms.txt")
# 画面+弹幕一体网页（由中继同源提供，避免浏览器跨域/缺 cookie 问题）
DANMU_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "danmu.html")

# 是否启用 ffmpeg 把纯 FLV 房间转成 HLS（默认关，绝大多数房间有原生 HLS）
FFMPEG_MODE = os.environ.get("FFMPEG_MODE", "0") == "1"

# ===== 自动分区抓取配置 =====
# 候选分区 id（运行时逐个验证，无效自动跳过）。
# 覆盖 B站 全部主流直播分区：1娱乐 2网游 3手游 5电台 6单机 9虚拟主播
# 10生活 11知识 13赛事 14聊天室 15互动玩法 16购物 等。
AUTO_AREA_IDS = [1, 2, 3, 5, 6, 9, 10, 11, 13, 14, 15, 16]
AUTO_AREA_COUNT = int(os.environ.get("AUTO_AREA_COUNT", "20"))  # 每区前 N 名在播房间
AUTO_AREA_TTL = int(os.environ.get("AUTO_AREA_TTL", "300"))     # 列表缓存秒数（默认5分钟）
AUTO_AREA_SORT = os.environ.get("AUTO_AREA_SORT", "online")     # online=按人气; live_time=按开播时间

UA = bili_api.USER_AGENT
REFERER = "https://live.bilibili.com"

# 房间信息缓存（避免播放器反复刷新时重复签名）
_cache = {}
_cache_lock = threading.Lock()
CACHE_TTL = 8  # 秒


def load_rooms():
    """读取 rooms.txt：每行 `房间号[,名称]`；# 开头为注释。"""
    rooms = []
    try:
        with open(ROOMS_FILE, encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line or line.startswith("#"):
                    continue
                parts = line.split(",", 1)
                rid = parts[0].strip()
                name = parts[1].strip() if len(parts) > 1 else ""
                if rid.isdigit():
                    rooms.append((int(rid), name))
    except FileNotFoundError:
        pass
    return rooms


# ===== 自动分区：按 B站分区拉当前在播房间，带 TTL 缓存 =====
_area_cache = {"ts": 0, "data": None}
_area_lock = threading.Lock()


def _clean_group(name):
    """清理 group-title 里的逗号/引号，避免 m3u 解析错乱。"""
    return (name or "其他").replace(",", " ").replace('"', " ").strip()[:18]


def fetch_auto_areas():
    """拉所有有效分区的在播房间。

    返回: [(area_name, [(room_id, uname, title), ...]), ...]
    已去重（同一主播出现在多个分区只保留首次）。
    单分区失败会自动重试 1 次；全程失败则返回空（由调用方回退到静态种子）。
    """
    grouped = []
    seen = set()
    for pid in AUTO_AREA_IDS:
        rooms = []
        for attempt in range(2):
            try:
                rooms = bili_api.get_area_room_list(pid, AUTO_AREA_COUNT, AUTO_AREA_SORT)
                if rooms:
                    break
            except Exception:
                pass
            time.sleep(0.6)
        if not rooms:
            continue
        area_name = _clean_group(rooms[0][3]) or f"分区{pid}"
        items = []
        for rid, uname, title, _an in rooms:
            if rid in seen:
                continue
            seen.add(rid)
            items.append((rid, uname, title))
        if items:
            grouped.append((area_name, items))
        time.sleep(0.3)  # 分区之间稍作间隔，降低被风控概率
    return grouped


def load_seed():
    """读取静态兜底种子（真实 B站 房间号，随包携带）。"""
    rooms = []
    try:
        with open(SEED_FILE, encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line or line.startswith("#"):
                    continue
                parts = line.split(",", 1)
                rid = parts[0].strip()
                name = parts[1].strip() if len(parts) > 1 else ""
                if rid.isdigit():
                    rooms.append((int(rid), name))
    except FileNotFoundError:
        pass
    return rooms


def load_danmu_html():
    """读取画面+弹幕网页（缺失时给出提示，不影响其它接口）。"""
    try:
        with open(DANMU_FILE, encoding="utf-8") as f:
            return f.read()
    except FileNotFoundError:
        return "<h2>danmu.html 缺失</h2><p>请确认 danmu.html 与 bili_relay.py 在同一目录。</p>"


def get_auto_areas():
    """带 5 分钟缓存的自动分区房间（多线程安全）。"""
    now = time.time()
    with _area_lock:
        c = _area_cache
        if c["data"] is not None and now - c["ts"] < AUTO_AREA_TTL:
            return c["data"]
    data = fetch_auto_areas()
    with _area_lock:
        _area_cache["data"] = data
        _area_cache["ts"] = now
    return data


def get_play_info_cached(room_id):
    now = time.time()
    with _cache_lock:
        c = _cache.get(room_id)
        if c and now - c["ts"] < CACHE_TTL:
            return c["data"]
    data = bili_api.get_room_play_info(room_id)
    with _cache_lock:
        _cache[room_id] = {"ts": now, "data": data}
    return data


URI_RE = re.compile(r'(URI=")([^"]+)(")')


def _rewrite_uri(m, base_url):
    inner = m.group(2)
    if inner.startswith("/proxy"):
        return m.group(0)
    absu = urllib.parse.urljoin(base_url, inner)
    return m.group(1) + "/proxy?u=" + urllib.parse.quote(absu, safe="") + m.group(3)


def rewrite_m3u8(text, base_url):
    out = []
    for line in text.splitlines():
        if line.strip().startswith("#"):
            out.append(URI_RE.sub(lambda m: _rewrite_uri(m, base_url), line))
        elif line.strip() == "":
            out.append(line)
        else:
            absu = urllib.parse.urljoin(base_url, line.strip())
            out.append("/proxy?u=" + urllib.parse.quote(absu, safe=""))
    return "\n".join(out)


def fetch_upstream(url, timeout=30):
    req = urllib.request.Request(url, headers={"User-Agent": UA, "Referer": REFERER})
    return urllib.request.urlopen(req, timeout=timeout)


def build_playlist():
    lines = ["#EXTM3U"]

    # 1) 自选房间（rooms.txt）：仅作固定补充，不逐个查 API（避免风控/卡顿）
    for rid, name in load_rooms():
        t = (name or f"房间{rid}").replace(",", " ").replace('"', " ")
        lines.append(f'#EXTINF:-1 tvg-name="{t}" group-title="B站-自选",{t}')
        lines.append(f"/live/{rid}.m3u8")

    # 2) 自动分区房间（按分区实时拉取，带缓存）
    try:
        areas = get_auto_areas()
    except Exception:
        areas = []
    if areas:
        for area_name, items in areas:
            grp = "B站-" + _clean_group(area_name)
            for rid, uname, title in items:
                t = (title or uname or f"房间{rid}").replace(",", " ").replace('"', " ")
                lines.append(f'#EXTINF:-1 tvg-name="{t}" group-title="{grp}",{t}')
                lines.append(f"/live/{rid}.m3u8")
    else:
        # 自动分区被限流/失败时，回退到静态种子（真实房间号），保证列表不为空
        for rid, name in load_seed():
            t = (name or f"房间{rid}").replace(",", " ").replace('"', " ")
            lines.append(f'#EXTINF:-1 tvg-name="{t}" group-title="B站-热门",{t}')
            lines.append(f"/live/{rid}.m3u8")

    return "\n".join(lines) + "\n"


class Handler(BaseHTTPRequestHandler):
    def _send(self, code, body, ctype="text/plain; charset=utf-8", raw=False):
        if isinstance(body, str):
            body = body.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Access-Control-Allow-Origin", "*")
        self.end_headers()
        if not raw or self.command != "HEAD":
            self.wfile.write(body)

    def do_GET(self):
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path
        qs = urllib.parse.parse_qs(parsed.query)
        try:
            if path in ("/", "/index.html"):
                self._send(200, self.index_html(), "text/html; charset=utf-8")
            elif path == "/bili.m3u":
                self._send(200, build_playlist(), "application/vnd.apple.mpegurl; charset=utf-8")
            elif path == "/status":
                self._send(200, json.dumps(self.status(), ensure_ascii=False), "application/json")
            elif path.startswith("/live/") and path.endswith(".m3u8"):
                self.handle_live(path[len("/live/"):-len(".m3u8")])
            elif path == "/proxy":
                self.handle_proxy(qs.get("u", [""])[0])
            elif path == "/danmu_info":
                self.handle_danmu_info(qs.get("room", [""])[0])
            elif path in ("/danmu", "/danmu.html"):
                self._send(200, load_danmu_html(), "text/html; charset=utf-8")
            elif path == "/hls.min.js":
                try:
                    with open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "hls.min.js"), "rb") as _f:
                        self._send(200, _f.read(), "application/javascript; charset=utf-8")
                except OSError:
                    self._send(404, "hls.min.js not found")
            else:
                self._send(404, "not found")
        except Exception as e:
            self._send(500, json.dumps({"error": str(e)}, ensure_ascii=False), "application/json")

    def index_html(self):
        return (
            "<h2>B站直播自托管中继</h2>"
            "<p>订阅源地址：<code>/bili.m3u</code>（自动分区房间 + 静态种子兜底 + rooms.txt 自选）</p>"
            "<p>单房间：<code>/live/&lt;房间号&gt;.m3u8</code></p>"
            "<p>状态：<code>/status</code></p>"
            "<p>自动分区：每区前 %d 名在播房间，列表缓存 %d 秒；若被 B站 限流则自动回退到 %d 个静态种子房间。</p>"
            "<p>播放器里把 <code>/bili.m3u</code> 加为订阅源即可（源更新左滑刷新）。</p>"
            "<p>想要弹幕？打开 <code>/danmu.html?room=&lt;房间号&gt;</code>（画面+弹幕一体网页，手机浏览器可用）。</p>"
            % (AUTO_AREA_COUNT, AUTO_AREA_TTL, len(load_seed()))
        )

    def status(self):
        fixed = load_rooms()
        out_fixed = []
        for rid, name in fixed:
            try:
                info = get_play_info_cached(rid)
                out_fixed.append({
                    "room_id": rid, "name": name or info.get("uname"),
                    "live": info.get("live_status") == 1,
                    "title": info.get("title"),
                    "has_hls": bool(info.get("hls")),
                })
            except Exception as e:
                out_fixed.append({"room_id": rid, "error": str(e)})
        try:
            areas = get_auto_areas()
            auto_stats = [{"area": an, "count": len(items)} for an, items in areas]
            auto_total = sum(len(i) for _, i in areas)
        except Exception:
            auto_stats, auto_total = [], 0
        using_seed = (auto_total == 0)
        seed_count = len(load_seed()) if using_seed else 0
        return {
            "ffmpeg_mode": FFMPEG_MODE,
            "fixed_rooms": out_fixed,
            "auto_areas": auto_stats,
            "auto_total": auto_total,
            "auto_ttl": AUTO_AREA_TTL,
            "using_seed_fallback": using_seed,
            "seed_count": seed_count,
        }

    def handle_live(self, room_id):
        if not room_id.isdigit():
            self._send(400, json.dumps({"error": "bad room id"}, ensure_ascii=False), "application/json")
            return
        try:
            info = get_play_info_cached(int(room_id))
        except Exception as e:
            self._send(502, json.dumps({"error": f"bilibili api: {e}"}, ensure_ascii=False), "application/json")
            return
        if info.get("live_status") != 1:
            self._send(404, json.dumps({"error": "房间未开播 (live_status != 1)"}, ensure_ascii=False), "application/json")
            return
        hls = info.get("hls")
        flv = info.get("flv")
        if hls:
            try:
                resp = fetch_upstream(hls, timeout=20)
                text = resp.read().decode("utf-8", "ignore")
                rewritten = rewrite_m3u8(text, hls)
                self._send(200, rewritten, "application/vnd.apple.mpegurl; charset=utf-8")
            except Exception as e:
                self._send(502, json.dumps({"error": f"上游HLS拉取失败: {e}"}, ensure_ascii=False), "application/json")
            return
        if flv and FFMPEG_MODE:
            # 占位：ffmpeg 转码模式（需本机有 ffmpeg）
            self._send(501, json.dumps({"error": "ffmpeg 转码模式尚未在本实例启用"}, ensure_ascii=False), "application/json")
            return
        self._send(404, json.dumps({"error": "该房间无可用 HLS 流（且未开启 ffmpeg 转码）"}, ensure_ascii=False), "application/json")

    def handle_proxy(self, url):
        if not url:
            self._send(400, "missing u")
            return
        url = urllib.parse.unquote(url)
        try:
            resp = fetch_upstream(url, timeout=30)
            ctype = resp.headers.get("Content-Type", "")
            data = resp.read()
        except Exception as e:
            self._send(502, json.dumps({"error": f"upstream: {e}"}, ensure_ascii=False), "application/json")
            return
        if "mpegurl" in ctype or data.lstrip()[:7] == b"#EXTM3U":
            text = data.decode("utf-8", "ignore")
            self._send(200, rewrite_m3u8(text, url), "application/vnd.apple.mpegurl; charset=utf-8")
        else:
            self._send(200, data, ctype or "application/octet-stream")

    def handle_danmu_info(self, room):
        if not room.isdigit():
            self._send(400, json.dumps({"error": "bad room id"}, ensure_ascii=False), "application/json")
            return
        try:
            info = bili_api.get_danmu_info(int(room))
        except Exception as e:
            self._send(502, json.dumps({"error": f"danmu info: {e}"}, ensure_ascii=False), "application/json")
            return
        self._send(200, json.dumps(info, ensure_ascii=False), "application/json")

    def log_message(self, *args):
        pass  # 静默日志


def main():
    server = ThreadingHTTPServer((HOST, PORT), Handler)
    print(f"[bili_relay] 监听 http://{HOST}:{PORT}")
    print(f"[bili_relay] 自选房间={len(load_rooms())} | 自动分区候选={len(AUTO_AREA_IDS)}个/每区{AUTO_AREA_COUNT}/缓存{AUTO_AREA_TTL}s")
    print(f"[bili_relay] 订阅源: /bili.m3u  状态: /status")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        server.shutdown()


if __name__ == "__main__":
    main()
