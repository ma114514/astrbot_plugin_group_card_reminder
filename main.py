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

from .card_rules import (
    BEIJING,
    choose_reminder_targets,
    invalid_cards,
    join_time,
    next_check,
    parse_check_times,
    parse_excluded_qq_ids,
    parse_group_ids,
    parse_keywords,
    parse_match_mode,
    reminder_messages,
)
from .daily_state import DailyState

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


@register(PLUGIN_NAME, "ma114514", "定时检查群名片并提醒", "0.2.1", "")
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
            groups,
            keywords,
            mode,
            check_times,
            single_limit,
            daily_limit,
            kick_limit,
            excluded_qq_ids,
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

    async def _verified_member(
        self, client, bot_id: int, group_id: int, user_id: int, settings: PluginSettings
    ) -> dict | None:
        """只接受同一群内仍不符合名片规则的普通成员。"""
        fresh = await asyncio.wait_for(
            client.call_action(
                "get_group_member_info",
                group_id=group_id,
                user_id=user_id,
                no_cache=True,
                self_id=bot_id,
            ),
            API_TIMEOUT,
        )
        if (
            not isinstance(fresh, dict)
            or str(fresh.get("user_id")) != str(user_id)
            or str(fresh.get("group_id", group_id)) != str(group_id)
            or fresh.get("role") != "member"
            or not invalid_cards(
                [fresh], settings.keywords, settings.mode, settings.excluded_qq_ids
            )
        ):
            return None
        return fresh

    async def _check_kicks(
        self,
        settings: PluginSettings,
        group_id: int,
        bot_id: int,
        client,
        invalid: list[dict],
        members: list[dict],
    ) -> tuple[list[dict], dict[int, int]]:
        """返回本次仍可提醒的成员及可累计次数的入群时间。"""
        limit = settings.kick_after_mentions
        if not limit and not self._state.has_strike_state(group_id):
            return invalid, {}

        # 同一个 QQ 号出现多条记录时无法确认角色和入群时间。
        by_id = {}
        for item in members:
            uid = int(item["user_id"])
            if (
                uid in by_id
                or str(item["user_id"]) != str(uid)
                or str(item.get("group_id", group_id)) != str(group_id)
            ):
                by_id[uid] = {}
            else:
                by_id[uid] = item
        memberships = {}
        if limit:
            for item in invalid:
                uid = item["user_id"]
                member = by_id[uid]
                if uid != bot_id and member.get("role") == "member":
                    joined = join_time(member)
                    if joined is not None:
                        memberships[uid] = joined
        rule = json.dumps([settings.mode, sorted(settings.keywords), limit], ensure_ascii=False)
        strikes = self._state.sync_strikes(group_id, rule, memberships)
        due = {uid for uid, count in strikes.items() if count >= limit}
        skip = set(due)
        for uid in sorted(due):
            if by_id.get(bot_id, {}).get("role") not in ("owner", "admin"):
                logger.error(f"[{PLUGIN_NAME}] 群 {group_id} 发送账号无管理权限，无法踢出 {uid}")
                break
            joined = memberships[uid]
            # 先持久化清零。若查询中断或身份不确定，下一轮从提醒重新开始。
            self._state.set_strike(group_id, uid, joined, 0)
            try:
                fresh = await self._verified_member(client, bot_id, group_id, uid, settings)
                if fresh is None:
                    continue
                current_joined = join_time(fresh)
                if current_joined != joined:
                    # 从列表扫描到踢出前复查之间重新入群。仍受本次和每日 @ 额度限制。
                    skip.remove(uid)
                    if current_joined is None:
                        del memberships[uid]
                    else:
                        memberships[uid] = current_joined
                    continue
                if self._stop.is_set() or self._settings() != settings:
                    return [], {}
                try:
                    await asyncio.wait_for(
                        client.call_action(
                            "set_group_kick",
                            group_id=group_id,
                            user_id=uid,
                            reject_add_request=False,
                            self_id=bot_id,
                        ),
                        API_TIMEOUT,
                    )
                except Exception:
                    # 只有再确认是同一次入群、仍需提醒时，才恢复计数供下次重试。
                    current = await self._verified_member(client, bot_id, group_id, uid, settings)
                    if current is not None and join_time(current) == joined:
                        self._state.set_strike(group_id, uid, joined, strikes[uid])
                    raise
                logger.info(f"[{PLUGIN_NAME}] 已将 {uid} 踢出群 {group_id}，未限制再次加群")
            except Exception as exc:
                logger.error(
                    f"[{PLUGIN_NAME}] 群 {group_id} 复查或踢出 {uid} 失败：{type(exc).__name__} {exc}"
                )
        return [item for item in invalid if item["user_id"] not in skip], memberships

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
                    remaining = self._state.remaining(group_id, day, settings.daily_mention_limit)
                    bot_id, client, invalid, members = await self._scan_group(
                        group_id,
                        settings.keywords,
                        settings.mode,
                        accounts,
                        settings.excluded_qq_ids,
                    )
                    invalid, memberships = await self._check_kicks(
                        settings, group_id, bot_id, client, invalid, members
                    )
                    if self._stop.is_set() or self._settings() != settings:
                        return
                    if remaining == 0:
                        self._state.claim(
                            group_id, day, check_time, limit=settings.daily_mention_limit
                        )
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
                        selected = choose_reminder_targets(invalid, selection_limit, mention_counts)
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
                        receipt = await asyncio.wait_for(
                            client.call_action(
                                "send_group_msg",
                                group_id=group_id,
                                message=message,
                                self_id=bot_id,
                            ),
                            API_TIMEOUT,
                        )
                        if (
                            not isinstance(receipt, dict)
                            or type(receipt.get("message_id")) is not int
                            or not receipt["message_id"]
                        ):
                            raise RuntimeError("未获得有效的消息回执，本批不累计提醒次数")
                        batch_ids = [
                            int(part["data"]["qq"]) for part in message if part["type"] == "at"
                        ]
                        self._state.record_sent_members(
                            group_id,
                            batch_ids,
                            {uid: memberships[uid] for uid in batch_ids if uid in memberships},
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
        lines.extend(f"{item['user_id']}：{item['card'] or '（未设置群名片）'}" for item in shown)
        if len(invalid) > len(shown):
            lines.append(f"……其余 {len(invalid) - len(shown)} 位未列出。")
        yield event.plain_result("\n".join(lines))
