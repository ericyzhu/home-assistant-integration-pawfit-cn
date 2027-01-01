# Pawfit（珀飞）国行版 Home Assistant 集成

面向 Pawfit（珀飞）国行版宠物定位器的社区 Home Assistant 集成：
定位、电量与充电、信号、每日活动量，以及紧跟、灯光、响铃控制。

本集成是非官方的逆向云端 API 实现，Pawfit 官方不提供支持。

本仓库 fork 自 [dansbaker/homeassistant-pawfit](https://github.com/dansbaker/homeassistant-pawfit)，
改为对接国行后端（`api.mypawfit.cn`，集成域 `pawfit_cn`），并做了以下差异适配：

- 后端地址与请求 UA 改为国行 App 的形态（`okhttp/5.0.0-alpha.14`）；
- 支持国行的宠物 / 共享返回结构（`listpet` 的 tracker 嵌套在宠物里，共享账号走 `listpetinvitee`）；
- 活动量接口兼容明文 JSON；
- 定位坐标做了 GCJ-02 → WGS-84 转换（国行后端返回高德坐标，直接给 HA 会偏约 600 米）；
- 共享账号拿不到型号时，用定位记录里的 `model` 回填；
- 提供简体中文界面翻译。

## 请使用单独的 Pawfit 账号

**不要用主账号。** Pawfit 的会话会挤掉 App 的登录。请新建一个账号，把宠物共享给它，
在 App 里用该账号接受共享后再切回主账号。Home Assistant 里填这个副账号的用户名和密码。

## 安装

需要 Home Assistant **2026.9 或更新版本**。

[![Open your Home Assistant instance and open a repository in the Marketplace.](https://my.home-assistant.io/badges/marketplace_repository.svg)](https://my.home-assistant.io/redirect/marketplace_repository/?repository=home-assistant-integration-pawfit-cn&owner=ericyzhu)

### 通过 Marketplace 自定义仓库安装

在 Marketplace 中添加自定义仓库 `https://github.com/ericyzhu/home-assistant-integration-pawfit-cn`，
安装完成后到 **设置 → 设备与服务 → 添加集成** 里搜索 **Pawfit Pet Tracker**。

### 手动安装

把本仓库的 `custom_components/pawfit_cn` 复制到 Home Assistant 配置目录的 `custom_components` 下，重启 Home Assistant 后添加集成。**只能配置一个 Pawfit 账号。**

凭据失效时 HA 会提示重新认证。连接失败和接口返回异常会与密码错误分开报告。

## 实体与控制

每个项圈提供：

- 定位 `device_tracker`：定位精度、最后上报时间、位置年龄，以及 `stale` 和 `data_cached` 属性；
- 电量百分比、充电状态、信号强度和最后上报时间；
- 今日步数、卡路里和活动时长（小时）；
- 紧跟、灯光和响铃三个开关、对应的状态二进制传感器与结束时间传感器（时间戳）。

三种模式都是 10 分钟定时（由 Pawfit 上报）。把对应开关关掉可提前结束。本地状态只在 API 确认后更新，
确认只代表指令已送达 Pawfit，不代表设备已经实际动作。结束时间传感器给出模式结束时刻（时间戳），
由前端自动显示相对倒计时；HA 侧只在模式开始/结束时写状态，不每秒刷新。模式开启后集成会按本地时钟
在 600 秒整自动发送一次停止请求（与手动关开关相同的 `stoptracking`），成功后开关立即置关；该请求失败
不会改动状态，由下一轮轮询以 Pawfit 上报为准。

账号下还有**定位**按钮、**定位中**二进制传感器和 API 今日请求计数传感器。实体 ID 取决于 HA 的命名规则和既有注册表；
升级时已有的 tracker 和模式实体 ID 会保留。

### 定位

**定位**会临时给每个项圈打开**紧跟**，并等待相对起始位置的**新**定位。拿到新位置后（或三分钟后）停止它自己打开的**紧跟**。
本来就在**紧跟**模式的项圈不受影响；定位期间手动按紧跟会接管该模式的归属。

位置依然最多每分钟检查一次。Locate 成功只代表 Pawfit 返回了更新的位置，不代表验证了 GPS 精度或宠物实际所在。

Locating 传感器给出 `waiting_for`、`last_result` 和 `cleanup_pending`。启动失败和停止未确认都会报告；
失败的停止最多自动重试三次，若 `cleanup_pending` 仍存在，请到 App 查看，或用「紧跟」开关关掉后再用 Locate。
卸载集成时只会停止 Locate 自己打开的 Find。

### 坐标说明

国行后端返回的是高德坐标系（GCJ-02）。集成读入定位后会自动转换为 WGS-84 再交给 Home Assistant，
所以使用 HA 自带地图或 `ha_cnmaps`（保持默认「坐标纠偏」开启）都能对齐。

### 轮询、断联与过期数据

- 定位、电量、信号和模式定时器：**每分钟一次账号请求**，两次请求硬性间隔至少 55 秒；额外的刷新请求不会绕过限制；
- 活动量：**每个项圈每 15 分钟一次**，并在 HA 时区的零点后刷新；
- 开关/按钮操作会额外增加命令请求，但不会触发更快的轮询；
- 短暂断联时，最近的读数会保留最多 **15 分钟**，并标记 `data_cached: true`；部分响应里缺失的项圈各自过期；
  认证失败会立刻要求重新认证；
- 缓存读数是最后已知数据。请结合 **最后上报时间**、`position_age_minutes` 和 `stale` 判断；地图上有标记不代表项圈在线；
  超过 15 分钟的位置图标会变成问号；
- 活动量请求失败时保留当天最后一次有效数值，不会清零；新的一天在成功拉取前为未知。

两个项圈的情况下，计划内请求约 **每天 1,632 次**（不含登录、重试和命令）。
诊断计数传感器包含每一次 HTTP 请求（含重试和命令），从集成加载开始计，本地零点重置。

### 同步轨迹到 Dawarich

集成可以把 Pawfit 的云端历史轨迹点（App「行程」页的 `listcoordinatezip`）推送到你自托管的
[Dawarich](https://dawarich.app) 时间线：

- 在 **设置 → 设备与服务 → Pawfit → 配置** 里先选择设备，再填写该设备的 Dawarich 地址
  （如 `https://dawarich.zhu.family`）和 API Key；每个设备只能设置一个 Dawarich 账号。保存前会校验地址可连通、
  Key 有效、points 接口可用；弹窗会分别报告连接失败、Key 无效、地址格式错误。设备列表会显示已配置/未配置。
- 设备的「启用此设备的同步」关闭即停用该设备同步（未配置的设备不会请求轨迹接口）。
- 首次为某台设备配置成功后会自动回填**最近 7 天**（Pawfit 最多只提供最近 7 天），按 24 小时分块拉取，
  失败时从断点续传；后续每 **15 分钟**同步**最近 1 小时**的窗口。窗口重叠没有问题：Dawarich 按
  `(经度, 纬度, 时间戳, 用户)` 去重，重复导入不会产生重复点。各设备的回填进度和错误状态互相独立。
- 手动同步：账号设备下的 **同步到 Dawarich** 按钮会立即同步所有已配置设备的最近 7 天
  （一个设备都没配置时按钮不可用）；也可以在 **开发者工具 → 动作** 调用服务 `pawfit_cn.sync_dawarich`，
  可选 `start` / `end`（日期时间），范围不早于 7 天前、不超过 7 天，都不填时默认同步最近 7 天。
  服务返回按 `tracker_id` 分开的结果（含设备名、已同步/跳过、`fetched`、`pushed`、`error`）。
- 坐标在推送前会从 GCJ-02 转为 WGS-84；`device_id` 为 `pawfit-cn-<trackerId>`，`horizontal_accuracy` 取
  Pawfit 的 `accuracy`。Dawarich 没有设备层，点位归属于与各自 API Key 对应的 Dawarich 账号，仅按 `tracker_id`
  区分轨迹。未配置 Dawarich 的设备在同步时会跳过。
- 同步失败不影响主轮询和实体状态；某台设备的 Dawarich 返回 401/403 时只暂停该设备的自动同步，
  不影响配置了其他账号的设备；重新保存配置后恢复。API Key 和 Pawfit 密码一样明文保存在 HA 的
  `.storage` 配置条目中。
- 旧版的账号级 `dawarich_url` / `dawarich_api_key` 会在首次启动时复制给当时已存在的设备并删除旧字段；
  之后新增的设备默认不配置，需要手动启用。

## 反馈问题

请在 [GitHub Issues](https://github.com/ericyzhu/home-assistant-integration-pawfit-cn/issues) 提交问题。
请附上 Home Assistant 版本、集成版本、项圈型号、预期行为、最后上报时间，以及数据是否标记为 stale/cached；
Locate 问题请附 `last_result` 和 `cleanup_pending`。分享前请去掉账号信息、令牌、项圈标识和精确坐标，
不要贴密码或带签名的 API 原始 URL。

### 可分享的诊断日志

如果 App 能登录但 Home Assistant 报凭据被拒，请在 **设置 → 设备与服务 → Pawfit → 启用调试日志**，
重试一次配置或重新认证，再关闭调试日志下载日志。反复重试或反复在 App 登录可能干扰诊断；
临时性的服务端限制有可能，但一个笼统的认证错误并不能证明这一点。

只分享包含 **`Pawfit diagnostic:`** 的行，并说明 HA/集成版本以及是否为共享的副账号。
这些行只记录固定的请求阶段/结果、HTTP 状态码、有界的数值型 `messageId`、响应数据类型，以及是否包含会话字段的布尔值；
不包含密码、邮箱、账号/宠物/项圈 ID、会话令牌、签名、URL、原始响应、供应商自由文本和位置数据。
下载的日志中其他行可能仍含隐私信息，分享前请自行检查。

示例（合成）：

```text
Pawfit diagnostic: stage=login outcome=accepted http_status=200 success=True message_id=unavailable data_type=object user_id_present=True session_id_present=True
Pawfit diagnostic: stage=shared_trackers outcome=http_error http_status=403 success=unavailable message_id=unavailable data_type=null user_id_present=False session_id_present=False
```

`login` 是登录请求；`shared_trackers` 是后续的宠物/项圈列表请求。`session_refresh` 表示请求返回 401/403 并触发了重新认证。
数值型错误码有助于归类，但本身不能证明密码错误或临时锁定。登录开始、成功和会话复用记在 info 级别，失败记在 warning 级别，
其余成功请求的诊断需要 debug 日志。`context`、`login_attempt`、`login_reason` 等固定标签都不含账号或会话标识。
请先开日志再提交凭据，以便包含最初的成功登录。

登录失败时也可以开启 **设置 → 设备与服务 → Pawfit → 启用调试日志** 后再提交一次凭据（不要中途重启或重载），
然后关闭日志下载，分享其中所有 `Pawfit diagnostic:` 行（含 `started`、`accepted`/`rejected`、`session_handoff`）。
`session_handoff` 的结果为 `stored`、`reused`、`absent` 或 `mismatch`，重启/重载后为 `absent` 是正常的。

本集成使用逆向的云端 API，接口可能变化；硬件行为还需要在不同型号上验证。时间敏感的场景请以 Pawfit App 为准。

## 开发

使用 Python 3.14 和独立环境：

```sh
python3.14 -m venv .venv
. .venv/bin/activate
python -m pip install -r requirements_test.txt
python -m pytest --cov=custom_components.pawfit_cn --cov-branch --cov-report=term-missing --cov-fail-under=95
ruff check custom_components tests
ruff format --check custom_components tests
```

`requirements_test.txt` 固定 HA 2026.9.4 测试环境；`requirements_test_2026_10.txt` 固定 HA 2026.10.4 环境，
需要在单独的环境里运行。测试使用合成的 API 响应和假时间，不会登录真实账号或操作真实项圈。
测试覆盖轮询限速、断联/恢复、部分响应、重新认证、异常响应、命令失败、Locate 的归属和清理、加载/卸载以及实体注册稳定性；
这些测试不能证明真实设备行为或未测试的 HA 版本兼容性。

## 许可证

[Apache 2.0](LICENSE)
