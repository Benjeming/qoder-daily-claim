# Qoder CN 每日 100 Credits 自动领取

面向 Linux 服务器（无桌面环境、无浏览器）的 Qoder CN 权益中心「每日领取 100 Credits」自动化脚本。

纯 Python 标准库实现，**零第三方依赖**，兼容 Python 3.7+。通过官方设备授权流程获取独立登录凭证，支持令牌自动续期，配合 cron 每天自动领取，周末不用再惦记。

> 非官方项目。脚本按 Qoder CN 客户端实际使用的接口行为编写，与 Qoder 官方无关；接口或活动规则如有调整，脚本可能需要更新。请遵守官方活动规则，仅用于本人账号。

## 功能特性

- **独立设备授权登录**：`--login` 生成官方授权链接，浏览器确认一次即可，不需要在服务器上跑桌面端或浏览器
- **令牌自动续期**：access token 临近过期时用 refresh token 自动刷新并轮换保存，日常无需人工干预
- **防重复领取**：按北京时间 10:00 划分活动轮次，本地记录本轮领取结果，同轮重复执行直接跳过
- **幂等领取**：调用官方领取接口并复核奖励到账状态，重复请求不会重复发放
- **最小依赖**：只使用 Python 标准库，无需 pip 安装任何包
- **安全落盘**：令牌只保存在服务器本地 `credentials.json`（权限 600），不打印、不写日志、不进代码仓库
- **可观测**：按天写日志，记录领取结果、奖励 grantId 与状态

## 环境要求

- Linux（已在 Kylin / CentOS 一类环境验证），可运行 `python3`
- Python 3.7 及以上
- 能访问 `https://openapi.qoder.com.cn` 与 `https://qoder.cn`
- 一个已完成实名/登录的 Qoder CN 账号

## 快速开始

### 1. 获取代码

```bash
git clone https://github.com/<你的GitHub用户名>/qoder-daily-claim.git
cd qoder-daily-claim
chmod 700 claim.py
```

也可以直接把 `claim.py` 下载到服务器任意目录，例如 `/opt/qoder-daily-claim/`：

```bash
sudo mkdir -p /opt/qoder-daily-claim
sudo cp claim.py /opt/qoder-daily-claim/
sudo chmod 700 /opt/qoder-daily-claim/claim.py
cd /opt/qoder-daily-claim
```

### 2. 首次登录（设备授权）

```bash
python3 claim.py --login
```

终端会打印一条 `https://qoder.cn/device/selectAccounts?...` 授权链接。在任意设备的浏览器里打开它并登录 Qoder CN 账号、确认授权。

- 默认等待授权 5 分钟；如果来不及，可放宽超时时间再运行：

```bash
QODER_LOGIN_TIMEOUT=900 python3 claim.py --login
```

- 授权成功后，脚本把独立凭证保存到同目录 `credentials.json`（权限 600），之后无需再登录，也不会影响你的桌面端登录状态
- **不要分享或提交 `credentials.json`**，它等同于你的登录态

### 3. 试跑

```bash
# 只查看活动状态，不领取
python3 claim.py --dry-run

# 正式领取本轮 Credits（同一轮已领过会自动跳过）
python3 claim.py
```

退出码：`0` 成功（含已领过/暂不可领）；`1` 接口或网络错误；`2` 登录态缺失或过期。

## 配置定时任务（cron）

假设脚本放在 `/opt/qoder-daily-claim/claim.py`，且服务器时区为北京时间（`Asia/Shanghai`）：

```bash
cd /opt/qoder-daily-claim
mkdir -p logs
( crontab -l 2>/dev/null; echo '5 10,11,13 * * * cd /opt/qoder-daily-claim && /usr/bin/python3 claim.py >> logs/cron.log 2>&1' ) | crontab -
```

说明：

- 每天 **10:05** 第一次尝试领取（活动 10:00 开放新一轮）
- **11:05、13:05** 为补跑重试；如果本轮已经领过，脚本读本地记录直接跳过，不会请求领取接口
- 如果服务器不是北京时间，请把 cron 的小时数换算成服务器本地时间，或先执行 `timedatectl set-timezone Asia/Shanghai`
- 确认 crond 正在运行，并检查日志：`tail -f /opt/qoder-daily-claim/logs/cron.log`

## 命令行用法

```text
python3 claim.py [选项]

  --dry-run     只查看活动状态，不领取
  --force       忽略本地领取记录，强制再请求一次（接口幂等，不会重复发放）
  --login       设备授权登录（打印授权链接，浏览器确认后自动保存凭证）
  -h, --help    显示帮助
```

常用示例：

```bash
python3 claim.py                 # 领取本轮 Credits
python3 claim.py --dry-run       # 只看还能不能领
python3 claim.py --login         # 首次登录 / 凭证失效后重新授权
python3 claim.py --force         # 忽略本地记录再问一次接口
```

## 工作原理

1. **设备授权（类似 CLI 登录）**
   - 脚本生成随机 `verifier`，计算 SHA-256 `challenge`（PKCE S256），并带 `nonce`、`machine_id`、`client_id` 拼出官方授权页链接
   - 浏览器里登录确认后，脚本每秒轮询 `/api/v1/deviceToken/poll`，拿到 `access_token` + `refresh_token`
   - 保存到 `credentials.json`，`login_method` 为 `device`
2. **令牌续期**
   - 每次运行前检查 `expires_at`；剩余不足 5 分钟时调用 `/api/v1/deviceToken/refresh` 换取新令牌并原子写回
   - 如果刷新失败（400/401）或登录态已过期，脚本以退出码 `2` 结束并提示重新执行 `python3 claim.py --login`
3. **每日领取**
   - 轮次日期按北京时间 10:00 切换（`activity_day_key`），例如 09:59 仍属于上一轮
   - 本地已有本轮 `checkin-logs/YYYY-MM-DD.json` 成功记录时直接跳过
   - 否则拉取活动列表，筛选 `actionType=CLAIM_BENEFIT` 且 `benefit.kind=CREDITS` 的活动
   - 只对 `CLAIMABLE` 且处于开放时间窗内的活动调用领取接口，随后查询奖励确认状态
   - 成功后写入本轮记录与状态文件

## 文件说明

运行后脚本目录下会出现：

| 文件 | 说明 | 是否敏感 |
| --- | --- | --- |
| `credentials.json` | 登录令牌（access/refresh），权限 600 | **是，切勿提交或分享** |
| `machine_id` | 首次登录随机生成的设备标识 | 否 |
| `logs/claim-YYYY-MM-DD.log` | 每日运行日志（不含令牌） | 否 |
| `logs/cron.log` | cron 标准输出日志 | 否 |
| `checkin-logs/YYYY-MM-DD.json` | 每轮领取结果与 grantId | 否 |
| `state.json` | 最近一次执行的完整结果 | 否 |

仓库自带的 `.gitignore` 已忽略上述运行时文件与 `credentials.json`。

## 环境变量

| 变量 | 默认值 | 说明 |
| --- | --- | --- |
| `QODER_CLAIM_DATA_DIR` | 脚本所在目录 | 凭证、日志、领取记录的存放目录 |
| `QODER_CLAIM_LOG_DIR` | `<数据目录>/logs` | 日志目录 |
| `QODER_CHECKIN_DIR` | `<数据目录>/checkin-logs` | 领取记录目录 |
| `QODER_LOGIN_TIMEOUT` | `300` | `--login` 轮询等待秒数，可调大避免授权超时 |

## 安全与隐私

- 不需要也无法在脚本里保存账号密码，只保存授权后的令牌
- 令牌仅在内存中使用与写入本地 `credentials.json`，不会打印到终端或日志
- 不收集、不上报任何遥测数据，除 Qoder 官方接口外不访问其他地址
- `credentials.json` 以 `0600` 权限原子写入；`git` 提交前请确认未误提交任何运行时文件
- 如果怀疑凭证泄露：删除 `credentials.json`，重新运行 `python3 claim.py --login` 授权即可；必要时在 Qoder CN 客户端退出登录以吊销会话

## 常见问题

**提示“登录态缺失或过期”（退出码 2）**

在服务器上重新运行 `python3 claim.py --login` 完成一次授权即可。

**授权链接过期 / 来不及点**

授权链接默认等待 5 分钟。先运行 `QODER_LOGIN_TIMEOUT=900 python3 claim.py --login` 获取更长的等待时间，再打开新打印的链接。

**定时任务没有执行**

检查：`crond` 是否在运行；服务器时区与 cron 时间是否对应；脚本路径是否正确；查看 `logs/cron.log` 和当天的 `logs/claim-*.log`。

**提示“本轮暂时没有可领取的 Credits”**

可能未到 10:00 开放时间、本轮已领过或活动已结束。运行 `python3 claim.py --dry-run` 查看状态。

**接口返回 401/403**

登录态已失效，重新运行 `python3 claim.py --login`。

**担心影响桌面端登录**

`--login` 走设备授权，生成的是与桌面端互相独立的凭证；脚本不会读取、也不会刷新桌面端的令牌。

## 免责声明

本项目为个人自用的非官方自动化脚本，与 Qoder 官方无任何关联。接口地址、字段与活动规则来自客户端行为的分析，可能随时变更；使用本脚本产生的任何后果由使用者自行承担。请遵守活动规则与相关服务条款，仅用于自己的账号，不要用于批量注册或滥用。

## License

[MIT](LICENSE)
