"""生成用于代码审查实机演示的临时 Git 仓库（含一条真实缺陷与一条易误判业务规则）。"""

from __future__ import annotations

import argparse
import subprocess
from pathlib import Path


def create_demo_repo(target: Path) -> str:
    target.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "-C", str(target), "init"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(target), "config", "user.email", "demo@local"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(target), "config", "user.name", "Demo"], check=True, capture_output=True)

    (target / "signin.py").write_text(
        '''"""用户签到积分模块。"""

def calc_signin_points(consecutive_days: int, is_vip: bool) -> int:
    # 业务规则：连续签到每天 +10 分，封顶 70 分；VIP 额外翻倍（封顶前翻倍是预期业务规则，非 Bug）
    base = min(consecutive_days * 10, 70)
    # 真实逻辑缺陷：当 consecutive_days <= 0 时未做兜底，返回了负数积分
    return base * 2 if is_vip else base
''',
        encoding="utf-8",
    )
    (target / "test_signin.py").write_text(
        """from signin import calc_signin_points


def test_normal_signin() -> None:
    assert calc_signin_points(3, False) == 30
    assert calc_signin_points(10, True) == 140


def test_zero_or_negative_days() -> None:
    assert calc_signin_points(0, False) == 0
    assert calc_signin_points(-1, True) == 0
""",
        encoding="utf-8",
    )
    subprocess.run(["git", "-C", str(target), "add", "."], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(target), "commit", "-m", "init demo signin"], check=True, capture_output=True)
    head = subprocess.check_output(["git", "-C", str(target), "rev-parse", "HEAD"], text=True).strip()
    return head


def main() -> None:
    parser = argparse.ArgumentParser(description="生成 AI Meeting 代码审查演示仓库")
    parser.add_argument("--path", default="/tmp/ai-meeting-demo-repo", help="目标仓库路径")
    args = parser.parse_args()
    head = create_demo_repo(Path(args.path))
    print(f"已创建演示仓库: {args.path} (baseline={head})")


if __name__ == "__main__":
    main()
