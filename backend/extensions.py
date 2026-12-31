import os

from flask import request
from flask_limiter import Limiter
from flask_limiter.util import get_remote_address


def client_ip():
    """
    Sau proxy của Render, remote_addr là IP proxy nên mọi người dùng chung một hạn mức.
    Render đi qua Cloudflare, nơi header CF-Connecting-IP được đặt lại ở rìa mạng; chỉ tin
    header này khi bật TRUST_CF_CONNECTING_IP (không bật ở môi trường khác để tránh giả mạo).
    """
    if os.environ.get("TRUST_CF_CONNECTING_IP", "").strip().lower() == "true":
        forwarded = request.headers.get("CF-Connecting-IP", "").strip()
        if forwarded:
            return forwarded
    return get_remote_address()


limiter = Limiter(
    key_func=client_ip,
    default_limits=[
        os.environ.get("RATELIMIT_DEFAULT", "120 per minute"),
        os.environ.get("RATELIMIT_DAILY", "1000 per day"),
    ],
    storage_uri=os.environ.get("RATELIMIT_STORAGE_URI", "memory://"),
)
