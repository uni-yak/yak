"""验证 Linux 原生扫描器的 YKH1 请求可跨任意读取边界。"""

import argparse
from pathlib import Path
import socket
import struct
import subprocess
import sys

SOURCE = b"import leaf;\nfunction main(): void {}\n"
INVALID = (2, "错误：无效的编译宿主输入流\n".encode("utf-8"), b"")
# 空帧已由宿主读完，E1018 来自扫描器而非协议拒绝。
EMPTY_SOURCE = (1, "错误 E1018 @ off=0\n构建失败：1 个错误\n".encode("utf-8"), b"")


def receive(scanner: Path, packets: list[bytes]) -> subprocess.CompletedProcess[bytes]:
    # 消息边界令短读必现；各包不跨字段，避免接收缓冲太短而丢弃包尾。
    sender, receiver = socket.socketpair(socket.AF_UNIX, socket.SOCK_SEQPACKET)
    with sender, receiver:
        sender.settimeout(10)
        for packet in packets:
            sender.sendall(packet)
        sender.shutdown(socket.SHUT_WR)
        return subprocess.run([str(scanner)], stdin=receiver, capture_output=True, timeout=10)


def check(scanner: Path, expected_output: bytes, expected_empty: tuple[int, bytes, bytes]) -> None:
    scanner = scanner.resolve(strict=True)
    fields = [b"YKH1"]
    for payload in (b"scan\0", b"src", SOURCE):
        fields.extend((struct.pack("<I", len(payload)), payload))
    request = b"".join(fields)
    words = {0, 1, 3, 5}

    def split(indices: set[int]) -> list[bytes]:
        return [packet for i, field in enumerate(fields)
                for packet in ([field[:1], field[1:2], field[2:]] if i in indices else [field])]

    valid = (0, expected_output, b"")
    cases = [
        ("连续输入", None, valid),
        ("头部分段", split(words), valid),
        ("正文分段", split({2, 4, 6}), valid),
        ("空正文", fields[:5] + [struct.pack("<I", 0)], expected_empty),
        ("长度截断", fields[:5] + [fields[5][:2]], INVALID),
        ("正文截断", fields[:6] + [fields[6][:-1]], INVALID),
    ]
    failed = False
    for label, packets, expected in cases:
        reply = (subprocess.run([str(scanner)], input=request, capture_output=True, timeout=10)
                 if packets is None else receive(scanner, packets))
        actual = (reply.returncode, reply.stdout, reply.stderr)
        if actual != expected:
            print(f"失败：{label}，预期 {expected!r}，实际 {actual!r}", file=sys.stderr)
            failed = True
        else:
            print(f"通过：{label}（退出 {reply.returncode}）")
    if failed:
        raise SystemExit(1)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("scanner", type=Path)
    check(parser.parse_args().scanner, b"leaf 0 12\n", EMPTY_SOURCE)
