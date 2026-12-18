"""T04 主动入会与接入隔离测试。"""

from __future__ import annotations

import asyncio
import json
import uuid
from pathlib import Path

import pytest

from ai_meeting.application.service import MeetingService
from ai_meeting.clock import FakeClock
from ai_meeting.config import AppConfig
from ai_meeting.domain.enums import ErrorCode
from ai_meeting.domain.errors import MeetingError


@pytest.mark.asyncio
async def test_t04_multi_room_and_same_code_reuse_isolation(tmp_path: Path) -> None:
    """同 IDE 两会话开两会、同短号重开、无权限查询与明文 binding 零泄漏。"""
    svc = MeetingService(config=AppConfig(data_dir=tmp_path / "data"), clock=FakeClock())

    # 会议 1
    c1 = await svc.create_room(
        request_id="c1", client_join_id="ide-sess-1", code="4001", topic="会议一", start_policy="manual"
    )
    r1, ba1 = c1["data"]["room_id"], c1["data"]["binding"]
    j1 = await svc.join_room(request_id="j1", client_join_id="ide-sess-2", code="4001", seat="B")
    bb1 = j1["data"]["binding"]

    # 会议 2（同时进行）
    c2 = await svc.create_room(request_id="c2", client_join_id="ide-sess-3", code="4002", topic="会议二")
    r2, ba2 = c2["data"]["room_id"], c2["data"]["binding"]

    # 跨会访问必须失败且不泄露信息
    with pytest.raises(MeetingError) as e_cross:
        await svc.status(room_id=r2, binding=ba1)
    assert e_cross.value.code == ErrorCode.BINDING_INVALID

    # 不存在房间与无效凭据返回一致的 BINDING_INVALID，不透露房间是否存在
    with pytest.raises(MeetingError) as e_missing:
        await svc.status(room_id=str(uuid.uuid4()), binding=ba1)
    assert e_missing.value.code == ErrorCode.BINDING_INVALID

    # 普通成员不能调用 meeting_control
    with pytest.raises(MeetingError) as e_forbid:
        await svc.control(room_id=r1, binding=bb1, request_id="ctrl-b", action="start")
    assert e_forbid.value.code == ErrorCode.FORBIDDEN

    # 手动模式必须等待主持人 start（ready 后仍在 LOBBY）
    await svc.ready(room_id=r1, binding=ba1, request_id="ra1")
    rb1 = await svc.ready(room_id=r1, binding=bb1, request_id="rb1")
    assert rb1["data"]["status"] == "LOBBY"

    # 主持人候场邀请 C 席并 start
    inv = await svc.control(room_id=r1, binding=ba1, request_id="inv-c", action="invite", seat="C", role="reviewer")
    assert inv["ok"] is True
    j1c = await svc.join_room(request_id="j1c", client_join_id="ide-sess-c", code="4001", seat="C")
    bc1 = j1c["data"]["binding"]
    await svc.ready(room_id=r1, binding=bc1, request_id="rc1")
    started = await svc.control(room_id=r1, binding=ba1, request_id="start-1", action="start")
    assert started["data"]["status"] == "RUNNING"

    # 结束会议 1 后复用短号 4001 创建新会议，旧 binding 不能进入新会
    await svc.admin_stop_room(room_id=r1, reason="测试结束")
    c_reuse = await svc.create_room(request_id="c3", client_join_id="ide-sess-4", code="4001", topic="新 4001 议题")
    r_new = c_reuse["data"]["room_id"]
    assert r_new != r1
    with pytest.raises(MeetingError) as e_old:
        await svc.status(room_id=r_new, binding=ba1)
    assert e_old.value.code == ErrorCode.BINDING_INVALID

    # 状态与历史响应绝对不能包含明文 binding
    st_json = json.dumps(await svc.status(room_id=r2, binding=ba2), ensure_ascii=False)
    hist_json = json.dumps(await svc.history(room_id=r1, binding=ba1), ensure_ascii=False)
    for secret in (ba1, bb1, bc1, ba2):
        assert secret not in st_json
        assert secret not in hist_json


@pytest.mark.asyncio
async def test_t04_concurrent_seat_race_and_revocation_precedence(tmp_path: Path) -> None:
    """并发抢占 B 席仅一人成功；换席撤销旧身份后禁止用旧 request_id 重读历史回执。"""
    svc = MeetingService(config=AppConfig(data_dir=tmp_path / "data"), clock=FakeClock())
    c = await svc.create_room(request_id="c1", client_join_id="host-a", code="4003", topic="并发抢席")
    rid = c["data"]["room_id"]
    ba = c["data"]["binding"]

    async def try_join(idx: int):
        try:
            return await svc.join_room(
                request_id=f"race-{idx}", client_join_id=f"client-{idx}", code="4003", seat="B"
            )
        except MeetingError as err:
            return err

    outcomes = await asyncio.gather(*[try_join(i) for i in range(10)])
    successes = [o for o in outcomes if isinstance(o, dict)]
    failures = [o for o in outcomes if isinstance(o, MeetingError)]
    assert len(successes) == 1
    assert len(failures) == 9
    assert all(f.code == ErrorCode.SEAT_TAKEN for f in failures)

    bb_old = successes[0]["data"]["binding"]
    await svc.ready(room_id=rid, binding=ba, request_id="ready-a")
    await svc.ready(room_id=rid, binding=bb_old, request_id="ready-b-keep")

    # 管理端换席：撤销旧 B 凭据
    rep = await svc.admin_replace_seat(room_id=rid, seat="B", reason="会话上下文丢失")
    assert rep["roster_rev"] == 2
    assert rep["status"] == "PAUSED"

    # 旧身份即使携带旧 request_id 重试，也必须先被撤销检查拦截（BINDING_INVALID）
    with pytest.raises(MeetingError) as e_revoked:
        await svc.ready(room_id=rid, binding=bb_old, request_id="ready-b-keep")
    assert e_revoked.value.code == ErrorCode.BINDING_INVALID
