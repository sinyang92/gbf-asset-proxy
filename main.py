import os
import json
import time
import hashlib
import logging
from email.utils import formatdate
from mitmproxy import http

from config import LOCAL_ROOT, TARGET_DOMAIN_PATTERN, CACHE_LOG_FILE, TRUST_LOCAL_PATTERN

_handler = logging.FileHandler(CACHE_LOG_FILE, mode="w", encoding="utf-8")
_handler.setFormatter(logging.Formatter("%(asctime)s %(message)s"))

logger = logging.getLogger("gbf_cache")
logger.setLevel(logging.INFO)
logger.addHandler(_handler)
logger.addHandler(logging.StreamHandler())

# flow.metadata 里用来记录"这次请求已带上本地缓存的校验头"的键
META_KEY = "gbf_cache_meta"


def is_target(host: str) -> bool:
    return bool(TARGET_DOMAIN_PATTERN.search(host))


def is_trust_local(path: str) -> bool:
    """匹配到这些路径规则时,只要本地有文件就直接用,不发条件请求验证"""
    return bool(TRUST_LOCAL_PATTERN.search(path))


def get_paths(url_path: str):
    rel_path = url_path.lstrip("/")
    local_file = os.path.join(LOCAL_ROOT, rel_path)
    meta_file = local_file + ".ext"
    return local_file, meta_file


EXCLUDE_RESPONSE_HEADERS = {
    "content-length", "content-encoding", "transfer-encoding",
    "connection", "keep-alive",
}


def filter_headers(headers) -> dict:
    """过滤掉不该照搬的响应头,保留其余全部(包括CORS相关的Access-Control-*)"""
    return {k: v for k, v in headers.items() if k.lower() not in EXCLUDE_RESPONSE_HEADERS}


def load_meta(meta_file: str):
    if os.path.exists(meta_file):
        try:
            with open(meta_file, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            return None
    return None


def save_meta(meta_file: str, headers, content: bytes):
    meta = {
        "LastModified": headers.get("Last-Modified"),
        "ETag": headers.get("ETag"),
        "at": int(time.time()),
        "md5": hashlib.md5(content).hexdigest(),
        "ct": headers.get("Content-Type", "application/octet-stream"),
        "headers": filter_headers(headers),
        "v": 1,
    }
    os.makedirs(os.path.dirname(meta_file), exist_ok=True)
    with open(meta_file, "w", encoding="utf-8") as f:
        json.dump(meta, f)


def build_headers_from_meta(meta: dict, refresh_date: bool = False) -> dict:
    """优先使用保存的完整响应头;兼容旧版本没有存 headers 字段的情况,退化为只给 Content-Type"""
    saved = meta.get("headers")
    if saved:
        headers = dict(saved)
    else:
        # 旧版本/旧工具留下的缓存记录没有保存完整响应头,只能用记录里已有的字段还原。
        # ETag / Last-Modified 必须带上:浏览器没有它们就既算不出新鲜期、也没法验证,每次都得重新请求。
        headers = {"Content-Type": meta.get("ct", "application/octet-stream")}
        if meta.get("ETag"):
            headers["ETag"] = meta["ETag"]
        if meta.get("LastModified"):
            headers["Last-Modified"] = meta["LastModified"]
    if refresh_date:
        # 保存下来的 Date / Age 是首次下载时的值。原样返回的话,浏览器会按"这份响应已经存在好几天"
        # 计算新鲜度,一到手就判定过期,之后每次刷新都要重新发请求。
        # 所以像真正的服务器那样,返回当前时间作为 Date,并去掉 Age。
        for key in [k for k in headers if k.lower() in ("date", "age")]:
            del headers[key]
        headers["Date"] = formatdate(usegmt=True)
    return headers


def serve_local(flow: http.HTTPFlow, local_file: str, meta: dict, refresh_date: bool = False) -> None:
    with open(local_file, "rb") as f:
        content = f.read()
    flow.response = http.Response.make(200, content, build_headers_from_meta(meta, refresh_date))


def request(flow: http.HTTPFlow) -> None:
    if not is_target(flow.request.pretty_host):
        return

    local_file, meta_file = get_paths(flow.request.path.split("?")[0])
    meta = load_meta(meta_file)

    if not (meta and os.path.exists(local_file)):
        return

    # 命中"完全信任本地"的路径规则(默认 img/sound):直接用本地文件,不发请求验证
    if is_trust_local(flow.request.path):
        # 只有这类资源(默认 img/sound)才刷新 Date,让浏览器能直接复用自己的磁盘缓存;
        # js/css 等走下面的 304 确认流程,保持原样,浏览器仍会每次来代理重新确认
        serve_local(flow, local_file, meta, refresh_date=True)
        logger.info(f"[直接命中,未验证] {flow.request.path}")
        return

    # 其余资源:给这次发往服务器的请求带上本地缓存的校验头,
    # 服务器回 304 就用本地文件,回 200 就更新本地缓存(见 response())
    for name in ("If-None-Match", "If-Modified-Since"):
        flow.request.headers.pop(name, None)
    if meta.get("ETag"):
        flow.request.headers["If-None-Match"] = meta["ETag"]
    if meta.get("LastModified"):
        flow.request.headers["If-Modified-Since"] = meta["LastModified"]
    flow.metadata[META_KEY] = meta


def response(flow: http.HTTPFlow) -> None:
    if not is_target(flow.request.pretty_host) or flow.response is None:
        return

    local_file, meta_file = get_paths(flow.request.path.split("?")[0])
    meta = flow.metadata.get(META_KEY)

    if meta is not None:
        # 这次请求带了本地缓存的校验头
        if flow.response.status_code == 304:
            serve_local(flow, local_file, meta)
            logger.info(f"[命中,304确认未变] {flow.request.path}")
            return
        if flow.response.status_code == 200:
            content = flow.response.content
            os.makedirs(os.path.dirname(local_file), exist_ok=True)
            with open(local_file, "wb") as f:
                f.write(content)
            save_meta(meta_file, flow.response.headers, content)
            logger.info(f"[已更新] {flow.request.path}")
        return

    if not os.path.exists(local_file) and flow.response.status_code == 200:
        content = flow.response.content
        os.makedirs(os.path.dirname(local_file), exist_ok=True)
        with open(local_file, "wb") as f:
            f.write(content)
        save_meta(meta_file, flow.response.headers, content)
        logger.info(f"[首次缓存] {flow.request.path}")

