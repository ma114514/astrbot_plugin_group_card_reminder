# 群名片定时提醒

每天按设定时间检查 QQ 群名片，给不符合规则的成员发送真正的 @。也可设置提醒次数：达到次数后，下次检查仍未改对名片，就将成员踢出。踢出不会限制其重新申请加群。

## 安装

从 [v0.2.1 Release](https://github.com/ma114514/astrbot_plugin_group_card_reminder/releases/tag/v0.2.1) 下载 `astrbot_plugin_group_card_reminder_v0.2.1.zip`，在 AstrBot 插件页上传并重载。插件用于 QQ OneBot v11（`aiocqhttp`）。

## 设置

| 配置项 | 默认值 | 用途 |
| --- | --- | --- |
| `group_ids` | 空 | 要检查的 QQ 群号，每项一个 |
| `excluded_qq_ids` | 空 | 白名单 QQ 号，每项一个；名单内成员不会收到 @，也不会被自动踢出 |
| `keywords` | 空 | 群名片要检查的文字，每项一条；区分大小写，不使用正则 |
| `match_mode` | 缺少关键词时提醒 | 可改为“包含关键词时提醒” |
| `check_times` | `09:00` | 每天检查的北京时间，每项一个 `HH:MM` |
| `single_mention_limit` | `0` | 每群每个检查时间最多 @ 多少人；`0` 不限额 |
| `daily_mention_limit` | `0` | 每群每天总共最多 @ 多少人；`0` 不限额 |
| `kick_after_mentions` | `0` | 连续收到多少次成功 @ 后启动踢人；`0` 关闭 |
| `reminder_text` | `请按群规定修改群名片。` | 群内 @ 消息前的文字 |

例如，关键词填“部门”，选择“缺少关键词时提醒”，群名片不含“部门”的成员会收到 @；选择“包含关键词时提醒”，则提醒含有“部门”的成员。两个方向都可用于自动踢人。群号也接受 `aiocqhttp:GroupMessage:群号` 格式。修改时间后请重载插件；当天已过去的时间点从次日开始运行。

设置 `kick_after_mentions=3` 时，成员第 3 次收到 @ 后仍有时间改名片。下一次检查仍不符合规则，才会被踢出。只有普通成员会被踢；群主、管理员和发送账号不会被踢。踢人只使用本次发送账号，该账号须有群管理权限。发送账号如果也不想收到 @，请将其 QQ 号填入白名单。

## 查看与发送规则

AstrBot 管理员可在目标群发送 `/群名片检查`，查看需要提醒的前 30 位成员和当前 @ 额度。预览不发送 @，也不占额度。

- 每条消息最多 @20 人，超过时分批发送，批次之间间隔 1 秒。同一群的多个检查时间共用每日总额度；两种额度都设置时，按较小的可用人数发送。
- 名额不够时，先提醒从未收到过本插件 @ 的成员；其余成员按历史成功 @ 次数抽取，次数每多一次，权重减半。同一时间点不会重复 @ 同一人。
- 只有取得有效消息编号的 @ 才能累计踢人提醒次数。次数绑定群、QQ 号和本次入群时间。名片改对、进入白名单、规则或阈值改变、重新入群都会清零。用于分配提醒名额的历史 @ 次数单独保留。
- 发送账号先检查成员列表，踢出前再实时检查角色、名片和入群时间。两次检查之间重新入群的成员仍可按额度收到新提醒。已达到阈值的同一批成员即使今日 @ 额度已用完也会接受复查。
- 复查失败或无法确认身份时不踢人，原计数清零。踢出失败后，仅当重新查询确认仍是同一次入群且名片仍不符合规则时才保留次数，等下次检查再试。
- 每群每个时间点每天只执行一次。发送前预留本次 @ 额度；发送失败时不会在当天同一时间点重试，也不退回额度。个人历史次数只在发送成功后增加。

群号、关键词或时间列表为空时不会扫描。协议端需支持 `get_login_info`、`get_group_member_list`、`send_group_msg`；启用自动踢人还需支持 `get_group_member_info` 和 `set_group_kick`。插件只使用 Python 标准库。

## 自动踢人的前提

OneBot 的成员列表和成员详情都需提供可靠的 `join_time`（入群时间，正整数 Unix 秒）。缺失、格式错误或晚于当前时间时只提醒，不累计踢人次数。升级后，未绑定入群时间的提醒不能用于踢人。

如果协议端复用旧入群时间，或成员在同一秒内重入，插件无法通过这个字段区分两次入群。复查和踢出是两次独立的 OneBot 请求。对入群时间可靠性有疑问时，请保留默认值 `kick_after_mentions=0`。

## 开发验证

在插件源码目录使用 Python 3.12、Ruff 和 AstrBot 4.30.4 的依赖环境，令 `ASTRBOT_SRC` 指向该版本宿主源码目录。集成测试在临时目录安装 ZIP，使用模拟 OneBot 对端验证管理员预览、提醒、重载、重新入群和停用。不会连接真实群。

```bash
python -m unittest discover -s tests -v
ruff check .
ruff format --check .
python -m compileall -q .
python scripts/package.py
python -m zipfile -t ../astrbot_plugin_group_card_reminder_v0.2.1.zip
PYTHONPATH="$ASTRBOT_SRC" python tests/integration_astrbot.py ../astrbot_plugin_group_card_reminder_v0.2.1.zip
```
