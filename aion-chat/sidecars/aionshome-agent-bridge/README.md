# AionsHome 自主委托桌面端桥接（Antigravity Sidecar）

`aionshome-agent-bridge` 是零 Token 消耗的本地桥接守护进程，用于把小家（AionsHome）的通用 Agent 委托队列接入桌面端 Antigravity：

- 轮询本机回环接口 `http://127.0.0.1:8080/api/agent-delegation/bridge/poll`
- 收到委托任务后通过 `agentapi` 唤醒桌面端 Antigravity 执行或返工，完全不争抢聊天 CLI 的串行锁
- 收到取消控制指令后尝试中止对应会话；如果客户端只支持发送停止请求，不报告已实际中止
- 作品与任务数据统一保存在 `aion-chat/data/agent_delegation/` 并纳入备份恢复

## 安装与切换权限档位

安装只写配置。随后在 Antigravity「自动化」页启用该 Sidecar，由桌面端为它启动守护进程并注入 `agentapi` 会话环境。普通终端单独运行守护进程可检查 HTTP，但不代表能创建桌面会话。[官方 Sidecar 说明](https://antigravity.google/docs/sidecars/)

隔离联调时把 `--endpoint` 和 `--artifacts-dir` 都指向测试实例。回传命令会沿用 Bridge 的实际 endpoint，不回落到生产 8080。

```bash
# 默认安全创作档（safe_creative）
python aion-chat/sidecars/aionshome-agent-bridge/install_sidecar.py

# 预授权可逆桌面惊喜档（desktop_surprise）
python aion-chat/sidecars/aionshome-agent-bridge/install_sidecar.py --tier desktop_surprise

# 开放自主工作档（open_workspace）
python aion-chat/sidecars/aionshome-agent-bridge/install_sidecar.py --tier open_workspace

# 随时撤销 Sidecar
python aion-chat/sidecars/aionshome-agent-bridge/install_sidecar.py --revoke
```
