"""B站直播播放地址解析（wbi 签名）。

核心思路：
  1. GET /x/web-interface/nav 拿到 wbi_img(img_url, sub_url)
  2. 用 img_hash+sub_hash 推导 mixinKey（固定 32 位 + 固定打乱顺序）
  3. 对目标接口参数做 wbi 签名（wts + 排序 + md5(w_rid)）
  4. 调 getRoomPlayInfo 拿到播放流，优先取原生 HLS(m3u8)，否则取 http-flv
"""

import hashlib
import time
import urllib.parse
import urllib.request
import json
import re

NAV_URL = "https://api.bilibili.com/x/web-interface/nav"
PLAYINFO_URL = "https://api.live.bilibili.com/xlive/web-room/v2/index/getRoomPlayInfo"

USER_AGENT = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0 Safari/537.36"
REFERER = "https://live.bilibili.com"

# wbi 固定打乱顺序
_MIXIN_ORDER = [
    46, 47, 18, 2, 53, 8, 23, 32, 15, 50, 10, 31, 58, 3, 45, 35, 27, 43, 5, 49,
    33, 9, 42, 19, 29, 28, 14, 39, 12, 38, 41, 13, 37, 48, 7, 16, 24, 55, 40,
    61, 26, 17, 0, 1, 60, 51, 30, 4, 22, 25, 54, 21, 56, 59, 6, 63, 57, 62, 11,
    36, 20, 34, 44, 52, 32, 55, 62,
]
# 上面末两位与标准实现重复，取前 32 位即可
_MIXIN_ORDER = _MIXIN_ORDER[:32]


def _get_json(url, params=None, headers=None, timeout=15):
    if params:
        url = url + "?" + urllib.parse.urlencode(params)
    h = {"User-Agent": USER_AGENT, "Referer": REFERER}
    if headers:
        h.update(headers)
    req = urllib.request.Request(url, headers=h)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8", "ignore"))


def _get_mixin_key(img_hash: str, sub_hash: str) -> str:
    raw = img_hash + sub_hash
    return "".join(raw[i] for i in _MIXIN_ORDER)[:32]


def _md5(s: str) -> str:
    return hashlib.md5(s.encode("utf-8")).hexdigest()


# 简单内存缓存 mixinKey（有效期足够长，nav 返回的 img 很少变）
_cache = {"mixin_key": None, "ts": 0}


def get_mixin_key(force=False):
    now = time.time()
    if not force and _cache["mixin_key"] and now - _cache["ts"] < 3600:
        return _cache["mixin_key"]
    nav = _get_json(NAV_URL)
    wbi = nav.get("data", {}).get("wbi_img", {})
    img_url = wbi.get("img_url", "")
    sub_url = wbi.get("sub_url", "")
    img_hash = re.search(r"/([0-9a-f]+)\.", img_url or "").group(1)
    sub_hash = re.search(r"/([0-9a-f]+)\.", sub_url or "").group(1)
    mk = _get_mixin_key(img_hash, sub_hash)
    _cache["mixin_key"] = mk
    _cache["ts"] = now
    return mk


def wbi_sign(params: dict, mixin_key: str = None) -> dict:
    if mixin_key is None:
        mixin_key = get_mixin_key()
    params = dict(params)
    params["wts"] = int(time.time())
    # 按 key 排序，urlencode（不编码），拼接 mixin_key，md5
    items = sorted(params.items(), key=lambda kv: kv[0])
    query = urllib.parse.urlencode(items)
    params["w_rid"] = _md5(query + mixin_key)
    return params


def get_room_play_info(room_id: int) -> dict:
    """返回结构化播放信息。

    返回: {
      "room_id": int,
      "title": str,
      "uname": str,
      "hls": str or None,   # 原生 HLS m3u8 地址（优先）
      "flv": str or None,   # http-flv 地址
      "live_status": int,   # 1=直播中
    }
    """
    mk = get_mixin_key()
    params = wbi_sign({
        "room_id": room_id,
        "protocol": "0,1",
        "format": "0,1,2",
        "codec": "0,1",
        "qn": 0,
        "platform": "web",
        "ptype": 8,
        "dolby": 5,
        "panorama": 1,
        "web_location": "444.8",
    }, mk)
    data = _get_json(PLAYINFO_URL, params)
    if data.get("code") != 0:
        raise RuntimeError(f"getRoomPlayInfo 失败 code={data.get('code')} msg={data.get('message')}")
    d = data["data"]
    playurl = d.get("play_url", {})
    streams = playurl.get("stream", [])
    hls = None
    flv = None
    for s in streams:
        for fmt in s.get("format", []):
            # protocol: 0=http-flv, 1=https-flv? 实际 protocol 字段: 0=flv,1=hls
            codec = fmt.get("codec", {})
            # codec 下有多个清晰度，取第一个 url_info
            for qn in codec.get("accept_qn", []):
                pass
            url_info = codec.get("url_info", [])
            if not url_info:
                continue
            base = url_info[0].get("host", "") + url_info[0].get("base_url", "")
            extra = url_info[0].get("extra", "")
            full = base + extra if extra else base
            proto = s.get("protocol", "")
            # protocol 字符串如 "http_stream"(flv) / "hls"
            if "hls" in proto and not hls:
                hls = full
            if "flv" in proto and not flv:
                flv = full
    return {
        "room_id": room_id,
        "title": d.get("title", ""),
        "uname": d.get("uname", ""),
        "hls": hls,
        "flv": flv,
        "live_status": d.get("live_status", 0),
    }


def get_live_room_id() -> int:
    """随便取一个正在直播的房间 id，用于自检。"""
    url = "https://api.live.bilibili.com/room/v1/Area/getList"
    data = _get_json(url, {"parent_area_id": 1, "page": 1, "page_size": 10, "platform": "web"})
    try:
        return data["data"][0]["roomid"]
    except Exception:
        # 退而求其次：用一直存在的官方房间
        return 23058


# 分区在播房间列表（免 wbi 签名，返回当前在线房间）
AREA_LIST_URL = "https://api.live.bilibili.com/room/v3/area/getRoomList"


def get_area_room_list(parent_id: int, page_size: int = 20, sort_type: str = "online"):
    """拉某直播分区当前在播房间（免签名）。

    返回: [(room_id:int, uname:str, title:str, area_name:str), ...]
    分区无效 / 被风控时返回空列表（不抛异常）。
    """
    params = {
        "platform": "web",
        # 关键：parent_area_id=分区id, area_id=0（传与分区相同的 id 反而 404）
        "parent_area_id": parent_id,
        "area_id": 0,
        "sort_type": sort_type,
        "page": 1,
        "page_size": page_size,
    }
    try:
        data = _get_json(AREA_LIST_URL, params, timeout=10)
    except Exception:
        return []
    if data.get("code") != 0:
        return []
    d = data.get("data", [])
    # B站 有时返回 list（房间数组），有时返回 dict（含 room_list）
    if isinstance(d, list):
        rl = d
    elif isinstance(d, dict):
        rl = d.get("room_list", []) or []
    else:
        rl = []
    out = []
    for r in rl:
        rid = r.get("roomid")
        if not rid:
            continue
        area_name = r.get("area_v2_parent_name") or r.get("parent_name") or ""
        out.append((int(rid), r.get("uname", ""), r.get("title", ""), area_name))
    return out


# 弹幕服务器连接信息（需 wbi 签名）
DANMU_INFO_URL = "https://api.live.bilibili.com/xlive/web-room/v1/index/getDanmuInfo"


def get_danmu_info(room_id: int) -> dict:
    """拿 B站 弹幕服务器连接信息（host/wss_port/token），供浏览器直连弹幕 WebSocket。

    返回: {"host": str, "wss_port": int, "token": str, "room_id": int}
    失败时抛出 RuntimeError（网页端据此降级：弹幕不可用但画面照常）。
    """
    mk = get_mixin_key()
    params = wbi_sign({
        "id": room_id,
        "type": 0,
        "web_location": "444.8",
    }, mk)
    try:
        data = _get_json(DANMU_INFO_URL, params, timeout=10)
    except Exception as e:
        raise RuntimeError(f"getDanmuInfo 请求失败: {e}")
    if data.get("code") != 0:
        # 偶发需要 buvid cookie，匿名拿不到令牌时直接报错让网页降级
        raise RuntimeError(f"getDanmuInfo 失败 code={data.get('code')} msg={data.get('message')}")
    d = data.get("data", {})
    host_list = d.get("host_list", []) or []
    host = None
    wss_port = 443
    for h in host_list:
        host = h.get("host")
        if h.get("wss_port"):
            wss_port = int(h.get("wss_port"))
            break
        if h.get("port"):
            wss_port = int(h.get("port"))
    if not host:
        raise RuntimeError("getDanmuInfo 未返回 host_list")
    return {
        "host": host,
        "wss_port": wss_port,
        "token": d.get("token", ""),
        "room_id": room_id,
    }


if __name__ == "__main__":
    rid = get_live_room_id()
    print("测试房间:", rid)
    info = get_room_play_info(rid)
    print(json.dumps(info, ensure_ascii=False, indent=2))
