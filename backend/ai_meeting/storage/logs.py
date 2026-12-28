"""本机服务与托管席位的日志轮转和尾部读取。"""

from pathlib import Path

MAX_LOG_BYTES = 5 * 1024 * 1024
BACKUPS = 2
TAIL_BYTES = 2 * 1024 * 1024


def _backup(path: Path, index: int) -> Path:
    return path.with_name(f"{path.name}.{index}") if index else path


def rotate_if_needed(path: Path, incoming: int = 0) -> bool:
    """达到阈值时轮换文件，同一路径仅由所属进程写入。"""
    try:
        size = path.stat().st_size
    except FileNotFoundError:
        return False
    if not size or size + incoming < MAX_LOG_BYTES:
        return False
    for index in reversed(range(BACKUPS)):
        source = _backup(path, index)
        if source.exists():
            source.replace(_backup(path, index + 1))
    return True


def tail_lines(path: Path, limit: int) -> list[str]:
    """从最近的日志向前按块读取，跨轮转文件补齐行数并限制读取总量。"""
    remaining = TAIL_BYTES
    newest = []
    for index in range(BACKUPS + 1):
        try:
            with _backup(path, index).open("rb") as stream:
                offset = stream.seek(0, 2)
                chunks = []
                breaks = 0
                while offset and remaining and breaks <= limit - len(newest):
                    count = min(16384, offset, remaining)
                    offset -= count
                    remaining -= count
                    stream.seek(offset)
                    chunk = stream.read(count)
                    chunks.append(chunk)
                    breaks += chunk.count(b"\n")
        except FileNotFoundError:
            continue
        lines = b"".join(reversed(chunks)).splitlines()
        if offset:
            # 块首可能截断多字节字符或 JSON 对象。
            lines = lines[1:]
        newest.extend(reversed(lines[-(limit - len(newest)):]))
        if len(newest) >= limit or not remaining:
            break
    return [line.decode("utf-8", errors="replace") for line in reversed(newest)]
