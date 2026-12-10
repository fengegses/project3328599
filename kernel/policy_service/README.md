# policy_service（A 侧 D2 Mock + D7 真实 sched_ext）

**项目：** ACE — 面向 openEuler 的自适应资源管控  
**接口依据：** \`docs/interface.md\` v0.2（2026-12-10）  
**归属：** \`kernel/policy_service/\`（负责人 A）  
**依赖：** Python 3 标准库，无第三方依赖

## 功能范围

D2 Mock 后端不加载真实 \`scx_*\` 二进制，不访问或修改 \`/sys/kernel/sched_ext\`。

| 方法 | 路径 | 作用 |
|---|---|---|
| GET | \`/policies\` | 返回五种策略、版本、切换成本和参数 Schema |
| POST | \`/apply\` | 校验并应用策略，模拟切换 |
| GET | \`/status\` | 返回 \`state\`、\`ops\`、\`uptime_ms\`、\`fallback\` |
| POST | \`/unload\` | 模拟卸载并恢复 \`disabled\` |

策略元数据与接口契约 v0.2 兼容：\`scx_simple\` 500ms、\`scx_rusty\` 300ms、\`scx_lavd\` 400ms、\`scx_bpfland\` 350ms、\`scx_ace\` 450ms（版本 0.1）。D2 Mock 返回五种策略；D7 real backend 只公布目标机已安装且可执行的 `scx_simple`、`scx_rusty`。

D2 Mock 按 \`kernel/README.md\` 约定，默认每次实际切换模拟 300ms；列表中的 \`switch_cost_ms\` 是策略元数据。可用 \`--switch-ms 0\` 加速测试。

## 契约行为

- HTTP/1.1 + UTF-8 JSON；正式传输为 Unix Domain Socket \`/run/ace/policy.sock\`。
- 本地调试支持 TCP \`127.0.0.1:8718\`。
- 相同策略 + 相同规范化 JSON 参数重复 apply，返回 \`switch_ms: 0\`。
- 切换期间状态为 \`enabling/disabling\`，并发 apply/unload 返回 \`E_BUSY\`。
- 模拟加载失败返回 \`E_LOAD_FAIL\`，并恢复切换前状态。
- \`--unsupported\` 模拟 sched_ext/BTF 不可用，返回 \`E_NOT_SUPPORTED\`。
- Watchdog fallback 可用 \`--fallback-on-start\` 或后端测试钩子模拟；保持到成功 apply 或 unload。
- apply 阻塞上限 3 秒；业务错误统一使用结构化 JSON。
- 日志默认写 \`/var/log/ace/policy_service.log\`；无权限时退回 stderr。

## TCP 本地开发

在仓库根目录执行：

\`\`\`bash
python3 kernel/policy_service/server.py --transport tcp --host 127.0.0.1 --port 8718
\`\`\`

另开终端：

\`\`\`bash
curl http://127.0.0.1:8718/policies
curl http://127.0.0.1:8718/status
curl -X POST http://127.0.0.1:8718/apply -H 'Content-Type: application/json' -d '{"policy":"scx_rusty","params":{}}'
curl http://127.0.0.1:8718/status
curl -X POST http://127.0.0.1:8718/unload -H 'Content-Type: application/json' -d '{}'
\`\`\`

也可运行 \`bash kernel/policy_service/run-dev.sh\`。

## 正式 Unix Socket

\`\`\`bash
sudo python3 kernel/policy_service/server.py --transport unix --socket /run/ace/policy.sock
\`\`\`

无 root 权限时可使用临时 socket：

\`\`\`bash
python3 kernel/policy_service/server.py --transport unix --socket /tmp/ace-policy.sock --switch-ms 0 --log-file /tmp/ace-policy_service.log
ACE_POLICY_SOCK=/tmp/ace-policy.sock python3 -m unittest tests.contract.test_backend -v
\`\`\`

## 故障模拟

\`\`\`bash
python3 kernel/policy_service/server.py --transport tcp --unsupported
python3 kernel/policy_service/server.py --transport tcp --switch-ms 0 --fail-policy scx_lavd
python3 kernel/policy_service/server.py --transport tcp --switch-ms 0 --fallback-on-start
\`\`\`

## 测试

在仓库根目录执行：

\`\`\`bash
python3 -m unittest discover -s kernel/policy_service/tests -v
\`\`\`

团队契约测试仍由 \`tests/contract/test_backend.py\` 管理。本模块不修改 \`agent/\`、\`tests/contract/\` 或 \`kernel/README.md\`。集成时另行运行：

\`\`\`bash
python3 -m unittest tests.contract.test_backend -v
ACE_POLICY_SOCK=/run/ace/policy.sock python3 -m unittest tests.contract.test_backend -v
\`\`\`

**D2 Mock 仍为默认模式；D7 真实 sched_ext 后端已集成，必须显式使用 `--backend scx --enable-real-scx` 启用。** 真实调度器加载、热切换、回滚与 watchdog 状态监测见 `D7.md`。真实内核验收请在指定 openEuler 6.12.119 目标机执行 `verify-d7-real.sh`；本地 Mock/假 sysfs 测试不替代真机验收。

## D7 真实 sched_ext

- 目标环境、热切换、失败回滚和 watchdog 说明：`D7.md`。
- 显式启动：`sudo ACE_ENABLE_REAL_SCX=1 ACE_EXPECTED_KERNEL=6.12.119 SCX_BIN_DIR=/usr/bin bash kernel/policy_service/run-scx.sh`。
- P1-0 真机验收：在另一终端执行 `sudo ACE_ENABLE_REAL_SCX=1 bash kernel/policy_service/verify-d7-real.sh`。
- 真机证据保存在 `/var/log/ace/d7-acceptance/`，不提交到仓库。CI 假 sysfs 测试不能代替目标机验证。
