"""在多个时间点检查 QQ 群名片包含条件，并汇总 @目标成员。"""

from __future__ import annotations

import asyncio
import json
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path

from astrbot.api import AstrBotConfig, logger
from astrbot.api.event import AstrMessageEvent, filter
from astrbot.api.star import Context, Star, StarTools, register

if __package__:
    from .card_rules import (
        BEIJING,
        choose_reminder_targets,
        invalid_cards,
        next_check,
        parse_check_times,
        parse_excluded_qq_ids,
        parse_group_ids,
        parse_keywords,
        parse_match_mode,
        reminder_messages,
    )
    from .daily_state import DailyState
else:
    from card_rules import (
        BEIJING,
        choose_reminder_targets,
        invalid_cards,
        next_check,
        parse_check_times,
        parse_excluded_qq_ids,
        parse_group_ids,
        parse_keywords,
        parse_match_mode,
        reminder_messages,
    )
    from daily_state import DailyState

PLUGIN_NAME = "astrbot_plugin_group_card_reminder"
API_TIMEOUT = 30


@dataclass(frozen=True)
class PluginSettings:
    group_ids: list[int]
    keywords: list[str]
    mode: str
    check_times: list[str]
    single_mention_limit: int
    daily_mention_limit: int
    kick_after_mentions: int
    excluded_qq_ids: set[int]


@register(PLUGIN_NAME, "ma114514", "定时检查群名片并提醒", "0.2.0", "")
class GroupCardReminder(Star):
    def __init__(self, context: Context, config: AstrBotConfig | dict | None = None):
        super().__init__(context)
        self.config = config if config is not None else {}
        self._state: DailyState | None = None
        self._task: asyncio.Task | None = None
        self._stop = asyncio.Event()
        self._run_lock = asyncio.Lock()

    async def initialize(self) -> None:
        data_dir = Path(StarTools.get_data_dir(PLUGIN_NAME))
        self._state = DailyState(data_dir / "daily_state.json")
        self._task = asyncio.create_task(self._scheduler(), name=f"{PLUGIN_NAME}:daily")

    async def terminate(self) -> None:
        self._stop.set()
        if self._task is not None:
            self._task.cancel()
            await asyncio.gather(self._task, return_exceptions=True)
            self._task = None
        async with self._run_lock:
            pass

    def _settings(self) -> PluginSettings | None:
        groups = parse_group_ids(self.config.get("group_ids", []))
        keywords = parse_keywords(self.config.get("keywords", []))
        if not groups or not keywords:
            return None
        mode = parse_match_mode(self.config.get("match_mode", "缺少关键词时提醒"))
        check_times = parse_check_times(self.config.get("check_times", []))
        excluded_qq_ids = parse_excluded_qq_ids(self.config.get("excluded_qq_ids", []))

        def read_limit(key: str, label: str) -> int:
            raw = self.config.get(key, 0)
            if type(raw) is int:
                value = raw
            elif isinstance(raw, str) and raw.isascii() and raw.isdigit():
                value = int(raw)
            else:
                raise ValueError(f"{label}必须是非负整数")
            if value < 0:
                raise ValueError(f"{label}必须是非负整数")
            return value

        single_limit = read_limit("single_mention_limit", "单次 @ 人数限额")
        daily_limit = read_limit("daily_mention_limit", "每日 @ 总人数限额")
        kick_limit = read_limit("kick_after_mentions", "自动踢人提醒次数")
        return PluginSettings(
            groups, keywords, mode, check_times, single_limit, daily_limit,
            kick_limit, excluded_qq_ids
        )

    async def _accounts(self) -> list[tuple[int, object]]:
        async def fetch_account(platform):
            try:
                client = platform.get_client()
                info = await asyncio.wait_for(client.call_action("get_login_info"), API_TIMEOUT)
                bot_id = int(info["user_id"])
                if bot_id > 0:
                    return bot_id, client
            except Exception as exc:
                logger.warning(f"[{PLUGIN_NAME}] 无法获取一个 QQ 账号的信息：{exc}")
            return None

        platforms = [
            platform
            for platform in self.context.platform_manager.get_insts()
            if platform.meta().name == "aiocqhttp"
        ]
        # 登录信息彼此独立，并发查询避免一个超时账号阻塞其他账号。
        accounts = await asyncio.gather(*(fetch_account(platform) for platform in platforms))
        return sorted((account for account in accounts if account is not None), key=lambda a: a[0])

    async def _scan_group(self, group_id: int, keywords, mode, accounts, excluded_qq_ids):
        for bot_id, client in accounts:
            try:
                members = await asyncio.wait_for(
                    client.call_action(
                        "get_group_member_list",
                        group_id=group_id,
                        no_cache=True,
                        self_id=bot_id,
                    ),
                    API_TIMEOUT,
                )
                invalid = invalid_cards(members, keywords, mode, excluded_qq_ids)
                return bot_id, client, invalid, members
            except Exception as exc:
                logger.warning(f"[{PLUGIN_NAME}] 账号 {bot_id} 查询群 {group_id} 失败：{exc}")
        raise RuntimeError("所有已连接 QQ 账号均无法获取完整群成员列表")

    async def _run_at(self, check_time: str, now: datetime | None = None) -> None:
        async with self._run_lock:
            try:
                settings = self._settings()
            except ValueError as exc:
                logger.error(f"[{PLUGIN_NAME}] 配置无效，本次不检查：{exc}")
                return
            if settings is None:
                return
            if check_time not in settings.check_times:
                return
            day = (now or datetime.now(BEIJING)).astimezone(BEIJING).date().isoformat()
            accounts = await self._accounts()
            if not accounts:
                logger.warning(f"[{PLUGIN_NAME}] 没有已连接的 aiocqhttp 账号，本次不检查")
                return
            for group_id in settings.group_ids:
                if self._stop.is_set():
                    return
                if self._state.claimed(group_id, day, check_time):
                    continue
                try:
                    remaining = self._state.remaining(
                        group_id, day, settings.daily_mention_limit
                    )
                    bot_id, client, invalid, members = await self._scan_group(
                        group_id,
                        settings.keywords,
                        settings.mode,
                        accounts,
                        settings.excluded_qq_ids,
                    )
                    # 踢人次数只属于当前名片规则；白名单、改名和离群都会清零。
                    roles = {int(item["user_id"]): item.get("role") for item in members}
                    eligible_ids = {
                        item["user_id"] for item in invalid
                        if item["user_id"] != bot_id and roles.get(item["user_id"]) == "member"
                    }
                    rule = json.dumps(
                        [settings.mode, sorted(settings.keywords), settings.kick_after_mentions],
                        ensure_ascii=False,
                    )
                    strikes = (
                        self._state.sync_strikes(group_id, rule, eligible_ids)
                        if settings.kick_after_mentions or self._state.has_strike_state(group_id)
                        else {}
                    )
                    due_ids = set()
                    if settings.kick_after_mentions:
                        due_ids = {
                            user_id for user_id in eligible_ids
                            if strikes.get(user_id, 0) >= settings.kick_after_mentions
                        }
                    for user_id in sorted(due_ids):
                        if roles.get(bot_id) not in ("owner", "admin"):
                            logger.error(f"[{PLUGIN_NAME}] 群 {group_id} 发送账号无管理权限，无法踢出 {user_id}")
                            break
                        try:
                            fresh = await asyncio.wait_for(
                                client.call_action(
                                    "get_group_member_info", group_id=group_id,
                                    user_id=user_id, no_cache=True, self_id=bot_id,
                                ), API_TIMEOUT,
                            )
                            if (
                                not isinstance(fresh, dict)
                                or int(fresh.get("user_id", 0)) != user_id
                            ):
                                continue
                            if fresh.get("role") in ("owner", "admin"):
                                self._state.set_strike(group_id, user_id, 0)
                                continue
                            if fresh.get("role") != "member":
                                continue
                            if not invalid_cards([fresh], settings.keywords, settings.mode,
                                                 settings.excluded_qq_ids):
                                self._state.set_strike(group_id, user_id, 0)
                                continue
                            # 先清零，成功踢出后重新入群也不会立刻再次被踢。
                            self._state.set_strike(group_id, user_id, 0)
                            try:
                                await asyncio.wait_for(
                                    client.call_action(
                                        "set_group_kick", group_id=group_id, user_id=user_id,
                                        reject_add_request=False, self_id=bot_id,
                                    ), API_TIMEOUT,
                                )
                            except Exception:
                                # 明确仍是同一群成员时恢复计数；查询不确定时保守地重新提醒。
                                try:
                                    current = await asyncio.wait_for(
                                        client.call_action(
                                            "get_group_member_info", group_id=group_id,
                                            user_id=user_id, no_cache=True, self_id=bot_id,
                                        ), API_TIMEOUT,
                                    )
                                    if (isinstance(fresh.get("join_time"), int)
                                            and fresh["join_time"] > 0
                                            and int(current.get("user_id", 0)) == user_id
                                            and current.get("join_time") == fresh["join_time"]):
                                        self._state.set_strike(group_id, user_id, strikes[user_id])
                                except Exception:
                                    pass
                                raise
                            logger.info(f"[{PLUGIN_NAME}] 已将 {user_id} 踢出群 {group_id}，未限制再次加群")
                        except Exception as exc:
                            logger.error(f"[{PLUGIN_NAME}] 群 {group_id} 踢出 {user_id} 失败：{exc}")
                    invalid = [item for item in invalid if item["user_id"] not in due_ids]
                    if remaining == 0:
                        self._state.claim(group_id, day, check_time,
                                          limit=settings.daily_mention_limit)
                        logger.info(f"[{PLUGIN_NAME}] 群 {group_id} 今日 @额度已用尽")
                        continue
                    # 两种额度同时生效，先取较小值；0 在配置中代表不限额。
                    limits = [
                        limit for limit in (settings.single_mention_limit, remaining) if limit
                    ]
                    selection_limit = min(limits) if limits else None
                    # 只有人数超额才需要历史次数，避免每次都扫描历史状态。
                    if selection_limit is None or len(invalid) <= selection_limit:
                        selected = invalid
                    else:
                        mention_counts = self._state.member_mention_counts(group_id)
                        selected = choose_reminder_targets(
                            invalid, selection_limit, mention_counts
                        )
                    messages = reminder_messages(selected, self.config.get("reminder_text", ""))
                    # 在发送前原子预留 @额度；失败或重载后不会超额或重复 @。
                    if not self._state.claim(
                        group_id,
                        day,
                        check_time,
                        limit=settings.daily_mention_limit,
                        member_ids=[item["user_id"] for item in selected],
                    ):
                        continue
                    for batch_index, message in enumerate(messages):
                        await asyncio.wait_for(
                            client.call_action(
                                "send_group_msg",
                                group_id=group_id,
                                message=message,
                                self_id=bot_id,
                            ),
                            API_TIMEOUT,
                        )
                        batch_ids = [
                            int(part["data"]["qq"]) for part in message if part["type"] == "at"
                        ]
                        self._state.record_sent_members(
                            group_id, batch_ids,
                            eligible_ids.intersection(batch_ids)
                            if settings.kick_after_mentions else set(),
                        )
                        if batch_index + 1 < len(messages):
                            await asyncio.sleep(1)
                    logger.info(
                        f"[{PLUGIN_NAME}] 群 {group_id} {check_time} 检查完成：{len(members)} 位成员，"
                        f"{len(invalid)} 位命中提醒条件，本次 @ {len(selected)} 位，"
                        f"发送 {len(messages)} 条提醒"
                    )
                except Exception as exc:
                    logger.error(f"[{PLUGIN_NAME}] 群 {group_id} 检查或提醒失败：{exc}")

    async def _scheduler(self) -> None:
        cursor = datetime.now(BEIJING)
        while not self._stop.is_set():
            try:
                check_times = parse_check_times(self.config.get("check_times", []))
                if not check_times:
                    await self._stop.wait()
                    return
                # 从上一轮计划时间继续排程；上一轮执行很慢时也不漏掉后续时间点。
                target = next_check(cursor, check_times)
                delay = max(0, (target - datetime.now(BEIJING)).total_seconds())
                try:
                    await asyncio.wait_for(self._stop.wait(), timeout=delay)
                    return
                except asyncio.TimeoutError:
                    if datetime.now(BEIJING).date() == target.date():
                        await self._run_at(target.strftime("%H:%M"), target)
                    cursor = target + timedelta(microseconds=1)
            except asyncio.CancelledError:
                raise
            except ValueError as exc:
                logger.error(f"[{PLUGIN_NAME}] 定时配置无效：{exc}")
                await self._stop.wait()
            except Exception:
                logger.exception(f"[{PLUGIN_NAME}] 定时检查失败")
                try:
                    await asyncio.wait_for(self._stop.wait(), timeout=60)
                except asyncio.TimeoutError:
                    pass

    @filter.command("群名片检查")
    async def check_cards(self, event: AstrMessageEvent):
        """管理员在已配置的群内预览不合格成员，不发送 @。"""
        if not event.is_admin():
            yield event.plain_result("只有 AstrBot 管理员可以检查群名片。")
            return
        group_id = event.get_group_id()
        if not group_id or not str(group_id).isdigit():
            yield event.plain_result("请在目标 QQ 群中使用此指令。")
            return
        try:
            settings = self._settings()
            if settings is None:
                yield event.plain_result("请先在插件设置中添加目标群号和关键词。")
                return
            if int(group_id) not in settings.group_ids:
                yield event.plain_result("此群未列入插件的目标群号。")
                return
            accounts = await self._accounts()
            if not accounts:
                yield event.plain_result("没有已连接的 QQ 账号，暂时无法检查。")
                return
            _, _, invalid, members = await self._scan_group(
                int(group_id),
                settings.keywords,
                settings.mode,
                accounts,
                settings.excluded_qq_ids,
            )
            remaining = self._state.remaining(
                int(group_id),
                datetime.now(BEIJING).date().isoformat(),
                settings.daily_mention_limit,
            )
        except (ValueError, RuntimeError) as exc:
            yield event.plain_result(f"检查失败：{exc}")
            return
        shown = invalid[:30]
        lines = [f"本群 {len(members)} 位成员中，{len(invalid)} 位需要提醒。"]
        if settings.single_mention_limit > 0:
            lines.append(f"单次 @限额：{settings.single_mention_limit} 人。")
        if settings.daily_mention_limit > 0:
            lines.append(f"今日剩余 @额度：{remaining}/{settings.daily_mention_limit} 人。")
        lines.extend(
            f"{item['user_id']}：{item['card'] or '（未设置群名片）'}" for item in shown
        )
        if len(invalid) > len(shown):
            lines.append(f"……其余 {len(invalid) - len(shown)} 位未列出。")
        yield event.plain_result("\n".join(lines))
