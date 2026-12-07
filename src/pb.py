"""通用 protobuf 线格式解析，用来摸清 QQ 消息 blob 的字段结构。"""

import sys


def read_varint(buf, pos):
    result = 0
    shift = 0
    while True:
        b = buf[pos]
        pos += 1
        result |= (b & 0x7F) << shift
        if not b & 0x80:
            return result, pos
        shift += 7


def walk(buf, depth=0, path=""):
    """返回 (path, 值) 列表；长度前缀里能当字符串的就当字符串，否则尝试继续递归。"""
    out = []
    pos = 0
    n = len(buf)
    while pos < n:
        try:
            key, pos = read_varint(buf, pos)
        except IndexError:
            break
        field, wire = key >> 3, key & 7
        here = f"{path}.{field}"
        try:
            if wire == 0:
                val, pos = read_varint(buf, pos)
                out.append((here, "varint", val))
            elif wire == 1:
                out.append((here, "fixed64", int.from_bytes(buf[pos:pos + 8], "little")))
                pos += 8
            elif wire == 2:
                size, pos = read_varint(buf, pos)
                chunk = buf[pos:pos + size]
                pos += size
                text = None
                try:
                    decoded = chunk.decode("utf-8")
                    if decoded.isprintable() and decoded:
                        text = decoded
                except UnicodeDecodeError:
                    pass
                if text is not None and size > 0:
                    out.append((here, "str", text))
                else:
                    sub = walk(chunk, depth + 1, here)
                    if sub:
                        out.extend(sub)
                    else:
                        out.append((here, "bytes", chunk[:40].hex()))
            elif wire == 5:
                out.append((here, "fixed32", int.from_bytes(buf[pos:pos + 4], "little")))
                pos += 4
            else:
                out.append((here, "skip-wire%d" % wire, None))
                break
        except (IndexError, ValueError):
            out.append((here, "broken", buf[pos:pos + 24].hex()))
            break
    return out


if __name__ == "__main__":
    data = sys.stdin.buffer.read()
    for path, kind, val in walk(data):
        print(f"{path:24s} {kind:10s} {repr(val)[:200]}")
