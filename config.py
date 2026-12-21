import os
import re

BASE_DIR = os.path.dirname(os.path.abspath(__file__))

LOCAL_ROOT = os.path.join(BASE_DIR, "cache")

TARGET_DOMAIN_PATTERN = re.compile(r"prd-game-a\d*-(granbluefantasy|gbf)\.akamaized\.net$")

CACHE_LOG_FILE = os.path.join(BASE_DIR, "cache_log.txt")

# 完全信任本地缓存的路径规则(正则):命中时只要本地文件存在就直接使用,
# 不发起条件请求验证(连ETag校验的网络往返都省掉)。
# 代价:如果服务器更新了这类资源,不会自动感知,会一直用旧版本,直到手动清空对应的本地缓存文件。
# 默认对图片(img)和音效(sound)生效,这类资源更新频率低,清空浏览器缓存后数量庞大,
# 逐个发条件请求的网络往返延迟是首次加载缓慢的主因。
TRUST_LOCAL_PATTERN = re.compile(r"/assets/(img|sound)/")
