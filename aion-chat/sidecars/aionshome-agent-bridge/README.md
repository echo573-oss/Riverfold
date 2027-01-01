# AionsHome 自主委托桌面端桥接（Antigravity Sidecar）

`aionshome-agent-bridge` 是零 Token 消耗的本地桥接守护进程，用于把小家（AionsHome）的通用 Agent 委托队列接入桌面端 Antigravity：

- 轮询本机回环接口 `http://127.0.0.1:8080/api/agent-delegation/bridge/poll`
- 收到委托任务后通过 `agentapi` 唤醒桌面端 Antigravity 执行或返工，完全不争抢聊天 CLI 的串行锁
- 收到取消控制指令后尝试中止对应会话；如果客户端只支持发送停止请求，不报告已实际中止
- 作品与任务数据统一保存在 `aion-chat/data/agent_delegation/` 并纳入备份恢复

## 浏览器创作怎么继续

保持 Antigravity 桌面端可用即可，不需要为了小家另开无界面浏览器。如果任务提示当前对话不在 Hub 窗口，请在 Antigravity 主窗口打开原来的「小家委托：…」会话，再在同一会话回复「继续」。助手会申请新轮次，不新建会话；登录或验证也在原会话由本人处理。

Flow Music 沿用当前订阅，不分个人积分、不设单次积分上限。看不到报价不等于免费：生成仍需取得一次性许可，只提交一次；能核实扣点时再报告。视频仍要求先核对网页报价。余额不足可先保存创意，不自动购买、不自动补做。

## 安装与切换权限档位

安装只写配置。随后在 Antigravity「自动化」页启用该 Sidecar，由桌面端为它启动守护进程并注入 `agentapi` 会话环境。普通终端单独运行守护进程可检查 HTTP，但不代表能创建桌面会话。[官方 Sidecar 说明](https://antigravity.google/docs/sidecars/)

隔离联调时必须使用独立名称（`--name`，例如 `aionshome-agent-bridge-dev`），并把 `--endpoint` 和 `--artifacts-dir` 都指向测试实例，以免覆盖正式 `aionshome-agent-bridge`（脚本也会默认拦截用非正式端口、自定义目录或独立 worktree 覆写正式名）。回传命令会沿用 Bridge 的实际 endpoint，不回落到生产 8080。联调结束后用 `--name <测试名> --revoke` 清理。

```bash
# 默认安全创作档（safe_creative）
python aion-chat/sidecars/aionshome-agent-bridge/install_sidecar.py

# 预授权可逆桌面惊喜档（desktop_surprise）
python aion-chat/sidecars/aionshome-agent-bridge/install_sidecar.py --tier desktop_surprise

# 开放自主工作档（open_workspace）
python aion-chat/sidecars/aionshome-agent-bridge/install_sidecar.py --tier open_workspace

# 隔离联调（不触碰正式配置；测完及时撤销）
python aion-chat/sidecars/aionshome-agent-bridge/install_sidecar.py --name aionshome-agent-bridge-dev --endpoint http://127.0.0.1:18083 --artifacts-dir D:/Temp/delegation-smoke/artifacts
python aion-chat/sidecars/aionshome-agent-bridge/install_sidecar.py --name aionshome-agent-bridge-dev --revoke

# 随时撤销正式 Sidecar
python aion-chat/sidecars/aionshome-agent-bridge/install_sidecar.py --revoke
```
