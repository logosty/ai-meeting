"""AI Meeting 本机命令行入口：start、stop、status、doctor、backup、restore、token、config-snippet。"""

from __future__ import annotations

import asyncio
import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

import httpx
import typer
import uvicorn

from ai_meeting import __version__
from ai_meeting.api.app import create_app
from ai_meeting.application.security import load_or_create_admin_token, redact_text
from ai_meeting.application.service import MeetingService
from ai_meeting.config import AppConfig
from ai_meeting.storage.database import Database

cli = typer.Typer(help="AI Meeting 本机多 IDE 协作协调服务")


@cli.command()
def version() -> None:
    """显示版本号。"""
    typer.echo(f"ai-meeting {__version__}")


@cli.command()
def start(
    host: str = typer.Option("127.0.0.1", help="监听地址（仅限本机回环）"),
    port: int = typer.Option(8765, help="监听端口"),
    daemon: bool = typer.Option(False, "--daemon", "-d", help="后台守护启动并写入 PID 文件"),
) -> None:
    """启动 AI Meeting 单进程服务。"""
    cfg = AppConfig(host=host, port=port)
    cfg.ensure_dirs()
    if daemon:
        if cfg.pid_path.exists():
            try:
                old_pid = int(cfg.pid_path.read_text().strip())
                os.kill(old_pid, 0)
                typer.echo(f"服务已在运行中 (PID={old_pid})。")
                raise typer.Exit(1)
            except OSError:
                cfg.pid_path.unlink(missing_ok=True)
        with open(cfg.log_path, "a", encoding="utf-8") as log_f:
            proc = subprocess.Popen(
                [sys.executable, "-m", "ai_meeting.cli", "start", "--host", cfg.host, "--port", str(cfg.port)],
                stdout=log_f,
                stderr=subprocess.STDOUT,
                start_new_session=True,
            )
        cfg.pid_path.write_text(str(proc.pid), encoding="utf-8")
        for _ in range(30):
            try:
                if httpx.get(f"http://{cfg.host}:{cfg.port}/health", timeout=0.3).status_code == 200:
                    break
            except Exception:
                time.sleep(0.1)
        typer.echo(f"AI Meeting 已后台启动 (PID={proc.pid}) -> http://{cfg.host}:{cfg.port}")
        return

    cfg.pid_path.write_text(str(os.getpid()), encoding="utf-8")
    try:
        app = create_app(config=cfg)
        uvicorn.run(app, host=cfg.host, port=cfg.port, workers=1, log_level="info")
    finally:
        cfg.pid_path.unlink(missing_ok=True)


@cli.command()
def stop() -> None:
    """停止后台运行的 AI Meeting 服务。"""
    cfg = AppConfig()
    if not cfg.pid_path.exists():
        typer.echo("未检测到运行中的 PID 文件。")
        return
    pid = int(cfg.pid_path.read_text().strip())
    try:
        os.kill(pid, signal.SIGTERM)
        for _ in range(20):
            time.sleep(0.15)
            try:
                os.kill(pid, 0)
            except OSError:
                break
        typer.echo(f"已停止服务 (PID={pid})。")
    except ProcessLookupError:
        typer.echo("进程已不存在，清理 PID 文件。")
    finally:
        cfg.pid_path.unlink(missing_ok=True)


@cli.command()
def status(
    host: str = typer.Option("127.0.0.1", help="监听地址"),
    port: int = typer.Option(8765, help="监听端口"),
) -> None:
    """查看本地服务健康状态。"""
    try:
        r = httpx.get(f"http://{host}:{port}/health", timeout=1.5)
        typer.echo(r.text)
    except Exception as exc:
        typer.echo(f"服务未运行或不可达 ({host}:{port}): {exc}")
        raise typer.Exit(1)


@cli.command()
def doctor(
    host: str = typer.Option("127.0.0.1", help="监听地址"),
    port: int = typer.Option(8765, help="监听端口"),
) -> None:
    """运行脱敏诊断检查（端口、版本、迁移、传输、策略与最近握手）。"""
    cfg = AppConfig(host=host, port=port)
    svc = MeetingService(config=cfg)
    report = svc.doctor_report()
    try:
        r = httpx.get(f"http://{cfg.host}:{cfg.port}/health", timeout=1.0)
        report["http_listening"] = r.status_code == 200
    except Exception:
        report["http_listening"] = False
    typer.echo(redact_text(json.dumps(report, ensure_ascii=False, indent=2)))


@cli.command()
def backup(
    output: Path | None = typer.Option(None, help="备份输出文件路径（默认写入 backups/ 目录）"),
) -> None:
    """使用 SQLite 在线一致性备份导出数据库副本（只读源库，不触发迁移）。"""
    cfg = AppConfig()
    if not cfg.db_path.exists():  # type: ignore[union-attr]
        typer.echo(f"错误：数据库文件不存在: {cfg.db_path}")
        raise typer.Exit(1)
    target = output or (cfg.backups_dir / f"ai-meeting-{int(time.time())}.db")
    saved = Database.backup_file_to(cfg.db_path, target)  # type: ignore[arg-type]
    typer.echo(f"备份完成: {saved}")


@cli.command()
def restore(
    backup_file: Path = typer.Argument(..., help="要恢复的备份数据库文件路径"),
) -> None:
    """停服校验后从备份恢复数据库，并自动保留旧库副本。"""
    cfg = AppConfig()
    if cfg.pid_path.exists():
        try:
            pid = int(cfg.pid_path.read_text().strip())
            os.kill(pid, 0)
            typer.echo("错误：请先运行 ai-meeting stop 停止服务后再执行恢复。")
            raise typer.Exit(1)
        except OSError:
            pass
    preserved = Database.restore_from(backup_file, cfg.db_path)  # type: ignore[arg-type]
    typer.echo(f"恢复成功。原数据库已保留为: {preserved}")


@cli.command()
def token() -> None:
    """显示本机管理令牌（用于登录 Web 管理面板）。"""
    cfg = AppConfig()
    cfg.ensure_dirs()
    tok = load_or_create_admin_token(cfg.admin_token_path)
    typer.echo(tok)


@cli.command("config-snippet")
def config_snippet(port: int = typer.Option(8765, help="服务端口")) -> None:
    """打印脱敏后的各 IDE MCP 配置样例。"""
    snippet = {
        "mcpServers": {
            "ai-meeting": {"url": f"http://127.0.0.1:{port}/mcp"},
        }
    }
    typer.echo(json.dumps(snippet, ensure_ascii=False, indent=2))


@cli.command("room-status")
def room_status(code: str = typer.Option("", help="按会议短号过滤（可选）")) -> None:
    """查看本地数据库中的会议列表与状态（只读，不泄露 binding）。"""
    cfg = AppConfig()
    db = Database(cfg.db_path)  # type: ignore[arg-type]
    with db.read() as conn:
        if code:
            rows = conn.execute(
                "SELECT room_id, code, topic, mode, status, phase, outcome, updated_at FROM rooms WHERE code = ? ORDER BY created_at DESC",
                (code,),
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT room_id, code, topic, mode, status, phase, outcome, updated_at FROM rooms ORDER BY created_at DESC LIMIT 20"
            ).fetchall()
        typer.echo(json.dumps([dict(r) for r in rows], ensure_ascii=False, indent=2))


@cli.command("room-stop")
def room_stop(
    room_id: str = typer.Argument(..., help="要终止的会议 room_id"),
    reason: str = typer.Option("命令行人工终止", help="终止原因"),
) -> None:
    """通过本机管理命令强制终止指定会议并生成阶段报告。"""
    svc = MeetingService(config=AppConfig())
    res = asyncio.run(svc.admin_stop_room(room_id=room_id, reason=reason))
    typer.echo(json.dumps(res, ensure_ascii=False, indent=2))


def main() -> None:
    cli()


if __name__ == "__main__":
    main()
