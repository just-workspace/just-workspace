#!/usr/bin/env python3
"""Postfix socketmap 서버 — 수신 도메인·사서함·별칭·발신자를 워크스페이스 백엔드에 조회한다.

메일 디렉터리 방식(MAIL_DIRECTORY_MODE=on)에서 user-patches.sh 가 supervisord 로 기동한다. 컨테이너 내부(127.0.0.1:10100)에서만
수신 대기하며 표준 라이브러리만 사용한다.

  virtual_mailbox_domains = socketmap:inet:127.0.0.1:10100:domain      virtual_alias_maps      = …:alias
  virtual_mailbox_maps    = socketmap:inet:127.0.0.1:10100:mailbox     smtpd_sender_login_maps = …:sender

백엔드 장애 시에도 수신 메일을 영구 거부하지 않는다.
  - 판정을 메모리에 보관한다(있음 POS_TTL, 없음 NEG_TTL).
  - 백엔드가 응답하지 않으면 STALE_MAX 이내의 "있음" 판정을 계속 사용한다. 사서함과 도메인의 "없음" 판정은 재사용하지 않는다.
    그 사이에 등록된 사용자의 메일이 영구 거부될 수 있기 때문이다. 별칭의 "없음"은 재사용한다. 사서함 주소는 모두 별칭 표에
    없으므로 재사용하지 않으면 기존 사서함도 수신할 수 없으며, 영구 거부는 사서함 표의 판정으로만 이루어진다.
  - 그 밖에는 TEMP 로 응답한다. Postfix 가 일시 거부(4xx)하고 발신 서버가 다시 보낸다.
"""

import asyncio
import json
import os
import sys
import time
import urllib.parse
import urllib.request

URL = os.environ.get("MAIL_DIRECTORY_URL", "http://backend:8000/api/internal/mail-directory/lookup")
KEY = os.environ.get("INTERNAL_API_KEY", "")
LISTEN = os.environ.get("MAIL_DIRECTORY_LISTEN", "127.0.0.1:10100")
POS_TTL, NEG_TTL, STALE_MAX = 60, 15, 72 * 3600
TIMEOUT = 5.0
CACHE_MAX = 50000
MAPS = ("domain", "mailbox", "alias", "sender")

# (표, 키) → (값 또는 None, 조회 시각)
_cache = {}


def log(msg):
    print(f"mail-directory: {msg}", file=sys.stderr, flush=True)


def fetch(name, key):
    """백엔드 조회(블로킹). 없으면 None, 장애이면 예외."""
    query = urllib.parse.urlencode({"map": name, "key": key})
    req = urllib.request.Request(f"{URL}?{query}", headers={"X-Internal-Key": KEY})
    with urllib.request.urlopen(req, timeout=TIMEOUT) as res:
        body = json.loads(res.read())
    if not body["found"]:
        return None
    if not isinstance(body["value"], str) or not body["value"]:
        raise ValueError("unexpected value")
    return body["value"]


def answer(value):
    return ("OK", value) if value is not None else ("NOTFOUND", "")


async def lookup(name, key):
    """socketmap 응답 (상태, 값). 상태는 OK | NOTFOUND | TEMP | PERM."""
    if name not in MAPS:
        return "PERM", "unknown map"
    key = key.strip().lower()
    if not key or len(key) > 320:
        return "NOTFOUND", ""
    now = time.monotonic()
    value, at = _cache.get((name, key), (None, None))
    if at is not None and now - at < (NEG_TTL if value is None else POS_TTL):
        return answer(value)
    try:
        fresh = await asyncio.to_thread(fetch, name, key)
    except Exception as e:
        if at is not None and now - at < STALE_MAX and (value is not None or name == "alias"):
            log(f"backend error ({type(e).__name__}), using the last answer for {name}")
            return answer(value)
        log(f"backend error ({type(e).__name__}), temporary failure for {name}")
        return "TEMP", "directory unavailable"
    _cache[(name, key)] = (fresh, now)
    if len(_cache) > CACHE_MAX:
        # 무작위 주소로 보내는 메일이 "없음"을 쌓으므로 오래된 것부터 삭제한다. "있음"은 장애 대비를 위해 나중에 삭제한다
        for k in sorted(_cache, key=lambda k: (_cache[k][0] is not None, _cache[k][1]))[:CACHE_MAX // 5]:
            del _cache[k]
    return answer(fresh)


def netstring(text):
    raw = text.encode()
    return b"%d:%s," % (len(raw), raw)


async def read_netstring(reader):
    size = int((await reader.readuntil(b":"))[:-1])
    if not 0 <= size <= 10000:
        raise ValueError("invalid netstring length")
    data = await reader.readexactly(size + 1)
    if data[-1:] != b",":
        raise ValueError("invalid netstring")
    return data[:-1].decode("utf-8", "replace")


async def handle(reader, writer):
    try:
        while True:
            name, _, key = (await read_netstring(reader)).partition(" ")
            status, value = await lookup(name, key)
            writer.write(netstring(f"{status} {value}"))
            await writer.drain()
    except (asyncio.IncompleteReadError, ConnectionError):
        pass
    except Exception as e:
        log(f"connection error: {type(e).__name__}")
    finally:
        writer.close()


async def main():
    if not KEY:
        sys.exit("mail-directory: INTERNAL_API_KEY is not set")
    host, _, port = LISTEN.rpartition(":")
    server = await asyncio.start_server(handle, host, int(port))
    log(f"listening on {LISTEN}")
    async with server:
        await server.serve_forever()


if __name__ == "__main__":
    asyncio.run(main())
