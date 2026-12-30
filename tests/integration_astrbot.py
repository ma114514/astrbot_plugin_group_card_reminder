"""在独立 AstrBot 数据目录中安装 ZIP，使用内存中的 OneBot 对端。"""

import asyncio
import json
import os
import shutil
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

NAME = "astrbot_plugin_group_card_reminder"


async def exercise(root, archive):
    from aiocqhttp import Event
    from aiocqhttp.api_impl import ResultStore
    from astrbot import __version__
    from astrbot.core import astrbot_config as config
    from astrbot.core import db_helper, sp
    from astrbot.core.astrbot_config_mgr import AstrBotConfigManager
    from astrbot.core.pipeline.context import PipelineContext
    from astrbot.core.pipeline.process_stage.method.star_request import StarRequestSubStage
    from astrbot.core.pipeline.waking_check.stage import WakingCheckStage
    from astrbot.core.platform.sources.aiocqhttp.aiocqhttp_platform_adapter import AiocqhttpAdapter
    from astrbot.core.star.context import Context
    from astrbot.core.star.star_manager import PluginManager
    from astrbot.core.umop_config_router import UmopConfigRouter
    from astrbot.core.utils.metrics import Metric

    print("AstrBot", __version__)
    config["wake_prefix"] = ["/"]
    config["admins_id"] = ["99"]
    router = UmopConfigRouter(sp)
    await router.initialize()
    profiles = AstrBotConfigManager(config, router, sp)
    await profiles.initialize()
    adapter = AiocqhttpAdapter(
        {"id": "test-qq", "ws_reverse_host": "localhost", "ws_reverse_port": 0},
        {},
        asyncio.Queue(),
    )
    platforms = SimpleNamespace(platform_insts=[adapter], get_insts=lambda: [adapter])
    context = Context(
        asyncio.Queue(),
        config,
        db_helper,
        Mock(),
        platforms,
        Mock(),
        Mock(),
        SimpleNamespace(default_persona=""),
        profiles,
        Mock(),
        Mock(),
    )
    manager = PluginManager(context, config)
    manager.reserved_plugin_path = str(root / "no-builtins")
    copy = root / archive.name
    shutil.copyfile(archive, copy)
    pipeline = PipelineContext(config, manager, "default")
    waking, handlers = WakingCheckStage(), StarRequestSubStage()
    await waking.initialize(pipeline)
    await handlers.initialize(pipeline)
    ids = iter(range(1, 100))

    async def dispatch(text, group=1234, sender=99):
        raw = Event(
            {
                "time": 1800000000,
                "self_id": 101,
                "post_type": "message",
                "message_type": "group" if group else "private",
                "sub_type": "normal",
                "message_id": next(ids),
                "group_id": group,
                "user_id": sender,
                "sender": {"user_id": sender, "nickname": "测试成员"},
                "message": [{"type": "text", "data": {"text": text}}],
                "raw_message": text,
            }
        )
        event = adapter.create_event(await adapter.convert_message(raw))
        await waking.process(event)
        replies = []
        if not event.is_stopped():
            async for _ in handlers.process(event):
                if result := event.get_result():
                    replies.extend(part.text for part in result.chain)
        return "\n".join(replies)

    from datetime import datetime, timedelta, timezone

    day = datetime(2026, 9, 22, 9, tzinfo=timezone(timedelta(hours=8)))
    members = {
        101: dict(user_id=101, group_id=1234, role="admin", card="部门", join_time=1),
        20: dict(user_id=20, group_id=1234, role="member", card="", join_time=2),
        30: dict(user_id=30, group_id=1234, role="member", card="", join_time=3),
        40: dict(user_id=40, group_id=1234, role="member", card=""),
    }
    sent, kicked = [], []

    class Peer:
        async def send(self, data):
            request = json.loads(data)
            action, params = request["action"], request["params"]
            if action == "get_login_info":
                result = {"user_id": 101}
            else:
                assert params["group_id"] == 1234
                assert params["self_id"] == 101
                if action == "get_group_member_list":
                    assert params["no_cache"]
                    result = list(members.values())
                elif action == "get_group_member_info":
                    assert params["no_cache"]
                    result = members[params["user_id"]]
                elif action == "send_group_msg":
                    sent.append(
                        [int(s["data"]["qq"]) for s in params["message"] if s["type"] == "at"]
                    )
                    result = {"message_id": len(sent)}
                elif action == "set_group_kick":
                    assert params["reject_add_request"] is False
                    kicked.append(params["user_id"])
                    members.pop(params["user_id"])
                    result = None
                else:
                    raise AssertionError(action)
            asyncio.get_running_loop().call_soon(
                ResultStore.add,
                {
                    "status": "ok",
                    "retcode": 0,
                    "data": result,
                    "echo": request["echo"],
                },
            )

    adapter.bot._wsr_api_clients["101"] = Peer()

    with patch.object(Metric, "upload", new=AsyncMock()):
        await manager.install_plugin_from_file(str(copy))
        metadata = context.get_registered_star(NAME)
        assert metadata.initialized
        assert Path(metadata.module.__file__).is_relative_to(root / "data/plugins")
        assert metadata.config["kick_after_mentions"] == 0
        metadata.config.update(
            group_ids=["1234"],
            keywords=["部门"],
            check_times=["09:00", "18:30"],
            kick_after_mentions=1,
        )
        await metadata.config.save_config_async()
        assert await manager.reload(NAME) == (True, None)
        plugin = context.get_registered_star(NAME).star_cls
        assert "只有 AstrBot 管理员" in await dispatch("/群名片检查", sender=20)
        assert "3 位需要提醒" in await dispatch("/群名片检查")
        assert not sent and not kicked
        await plugin._run_at("09:00", day)
        assert sent == [[20, 30, 40]] and not kicked, (sent, kicked)
        assert await manager.reload(NAME) == (True, None)
        assert plugin._task is None
        plugin = context.get_registered_star(NAME).star_cls
        members[20]["join_time"] = int(day.timestamp()) + 3600
        await plugin._run_at("18:30", day)
        assert kicked == [30] and sent[-1] == [20, 40], (sent, kicked)
        await plugin._run_at("18:30", day)
        assert len(sent) == 2 and len(kicked) == 1
        await plugin._run_at("09:00", day + timedelta(days=1))
        assert kicked == [30, 20] and sent[-1] == [40], (sent, kicked)
        print("Reminded", sent, "simulated kicks", kicked)
        await manager.turn_off_plugin(NAME)
        assert plugin._task is None


async def run(root, archive):
    from astrbot.core import db_helper, sp

    try:
        await db_helper.initialize()
        await sp.initialize()
        await exercise(root, archive)
    finally:
        await sp.close()
        await db_helper.engine.dispose()


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as directory:
        for item in ("config", "plugins"):
            (Path(directory) / "data" / item).mkdir(parents=True)
        os.environ["ASTRBOT_ROOT"] = directory
        sys.path.insert(0, directory)
        asyncio.run(run(Path(directory), Path(sys.argv[1]).resolve()))
    print(NAME, "ZIP install, commands, simulated OneBot, reload and shutdown passed")
