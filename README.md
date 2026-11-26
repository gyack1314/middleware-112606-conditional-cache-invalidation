# 回放目录网关：条件缓存与成组失效

练习工作台从一套回放目录读取文件说明和可选语言：同一地址按 `language` 返回
`zh`/`en` 两种表示，打开详情会带 `layout=detail`，并在**另一个地址**
`/availability/...` 查询条目可用性。本项目在工作台与合成源站之间实现一个
**只用 Python 3.11 标准库**的缓存网关，重点保证：

- 变体严格隔离，弱 etag 跨语言复用时不会串正文；
- 共享新鲜期内直接应答，客户自带验证标记时区分 `304 确认` 与 `200 新正文`；
- `304` 只能作用于 validate 时按 **etag + basis + 变体**精确绑定的那份表示，
  没有可信本地正文时绝不用 `304` 冒充数据；
- 编辑方发布成组 `floors` 后，依赖条目的表示立即失去新鲜担保；迟到的旧 `304`
  不能宣布新旧条目一致，低下限重验证不能给更高要求的请求盖章；
- 只有证明 `versions` 越过边界的**新结果**才能兑现对应变体的编辑部分；
  一个语言/变体更新不代表其它语言也更新；
- 同等条件的等待请求共享同一次实际重验证；
- 旧表示退入 history 仅供诊断，任何迟到响应不得使其回流当前共享缓存；
- 状态（含正文、等待请求、票、编辑兑现进度、id 序列）原子落盘，
  **重启后可离线核对正文来自哪个变体/版本/ticket/boot，以及一次编辑还缺哪部分**。

---

## 1. 快速开始

```bash
# 原有资料读取器与它的边界测试（保持通过）
python3 scenario_reader.py examples
python3 -m unittest discover -v

# 直接回放随包两个演练场景（中文值班报告）
python3 gateway.py examples/late-304-after-edit.jsonl
python3 -m cachegateway replay examples/varied-cache-and-client-conditional.jsonl

# 机器可读：每个请求拿到什么、每次编辑哪部分兑现
python3 gateway.py verdict examples/late-304-after-edit.jsonl

# 本地合成目录 + 合成源站 + 工作台的完整端到端演练
# （冷取 → 命中/直接304 → 成组编辑 → 迟到304 → 重启核对 →
#   retry 分批兑现 → allow_stale 读旧 → 源站第二批 → 整组兑现）
python3 -m cachegateway demo

# 交互式工作台（值班员 inspect / retry / allow-stale / fail / restart）
python3 -m cachegateway workbench
#   req r1 doc zh            发请求（doc=/catalog/guide-1，avail=另一地址）
#   retry r1                 按网关建议完成 validate+合成源站 origin 交换
#   allow-stale r1           inspect 后显式决定让原等待请求读旧（带版本/lag）
#   fail r1 [原因]           让要求最新的等待请求显式失败
#   edit g entry=2 file=4    发布成组编辑；publish zh|en|detail-en|avail 让源站发 v2

# 持续接收线上 JSONL 消息流（逐行处理、逐行 flush；进程重启后自动重载 state）
tail -f live.jsonl | python3 -m cachegateway stream --state-dir .gateway-state/live

# 另开一个进程离线核对持久化状态
python3 -m cachegateway inspect --state-dir .gateway-state/demo --all
python3 -m cachegateway inspect --state-dir .gateway-state/demo --edit catalog-2
python3 -m cachegateway inspect --state-dir .gateway-state/demo --uri /catalog/guide-1
python3 -m cachegateway inspect --state-dir .gateway-state/demo --request strict-zh
```

所有子命令：`replay`（多文件，每场景独立状态目录）、`stream`（持续 stdin）、
`verdict`（单场景结论 JSON）、`inspect`（离线检查）、`demo`、`workbench`。

---

## 2. 输入消息契约

每个 JSONL 文件是一段独立输入记录。每行包括整数秒点 `at`、消息名称 `kind` 与对象
`record`。`at` 代表中间件收到消息的时刻，同一秒内按行序提交。业务时间和对应回执引用
写在 `record` 中。uri 为合成路径；`headers` 为参与选择的请求头；`vary` 为源响应声明的
头名；etag 只对目标表示有意义；dependency 版本以目录条目为单位。合成源允许不同表示
复用弱验证标记；**同一标记不代表两个表示可互换**。

- **request**　`id`/`uri`/`headers`，`if_none_match` 是客户端的标记；
  `allow_stale` 决定能否返回标明落后的历史。
- **validate**　`ticket` 关联请求 `id`，记录是否携带 `etag` 与旧表示版本 `basis`。
- **origin**　`ticket` 的源站响应：`200` 有 `body`/`etag`/`vary`/`versions`/`ttl`/`shared`；
  `304` 须给出所确认的 `etag` 和能证明的 `versions`。
- **edit**　`edit` 名及 `floors`，指定成组变更后各 dependency 的最低版本。
- **inspect**　查看 `uri`、编辑变更（`edit`）或请求处理（`id`）；空对象为总览。
- **restart**　网关重启：走真实的“原子落盘 → 丢弃内存 → 从 state 文件加载”路径。

登记的 kind 见 `examples/message_types.json`。

---

## 3. 判定规则与输出事件

核心实现在 `cachegateway/core.py`。每条输入消息产出若干事件（文本模式渲染为中文报告，
`--format json` 输出 envelope JSONL）：

| 事件 `type` | 含义 |
| --- | --- |
| `request_accepted` | 受理请求，记录当前全局 `required_floors` |
| `cache_response` | 交付工作台：`status=304/200`、`action=not_modified/body`、`stale`、`lag`、`reasons`、`provenance`、正文 |
| `waiting` | strict 调用尚不能被满足；给出 `suggested_action`（`conditional_revalidate` 带精确 etag+basis，或 `clean_fetch` 不带标记）以及是否可共享在途票 |
| `ticket_opened` | 一次源站验证；`mode=full/conditional`、精确 `target_rep_id`、`trusted_local_body`、`coalesced_ids`、警告 |
| `edit_published` | 成组边界；列出受影响 part 与发布时 lag、低于边界的在途票 |
| `origin_applied` | 源站结果处置：`stored` / `delivered_not_cached` / `not_modified_confirmed` / `late_304_superseded_by_edit_boundary` / `late_304_ignored_history` / `confirmed_without_local_body` / `rejected_validator_mismatch` 等 |
| `inspect_report` | `uri_report` / `edit_report` / `request_report` / `overview_report` |
| `restarted` | 从磁盘恢复后的 boot、变体数、等待请求数、在途票数 |

关键规则：

1. **变体键**：`(uri, 响应 vary 所点名的头取值)`。弱 etag 相同也不合并。
2. **新鲜度**：`now < stored_at + ttl` 且无编辑 lag 且未被 vary 新维度硬阻挡，
   才算共享新鲜命中。新鲜且客户 `if_none_match == etag` → 网关直接给客户 `304`
   （无正文）；标记不匹配 → `200` 带正文。
3. **编辑边界**：`global_floors[dep] = max(所有 edit floor)`。表示的 `versions`
   （连同其 lineage 历史上声明过的依赖）与 floors 比较得到 lag。strict 有 lag 时
   等待并建议**干净全量取**；`allow_stale=true` 立即得到带 `stale:true`、
   当前 `versions`、`lag`（哪个 dep 从几到需要 ≥几）和原因的历史正文。
4. **304 精确绑定**：validate 的 `etag+basis+变体` 解析到唯一 `rep_id`。
   跨变体复用的 etag 拒绝绑定。条件票的证明上限就是它实际送出的 `basis`；
   低于当前 floor 时处置为 `late_304_superseded_by_edit_boundary`，strict 等待者
   不被盖章。
5. **无正文不冒充**：绑定不到可信共享正文时，源站 `304` 只能转发给**自己持有匹配
   token** 的客户一个确认；要正文的请求保持等待并被建议 clean fetch。
6. **vary 变化**：网关维护该 uri “曾声明过的选择头并集”。当新响应扩展 vary
   （如 `language → language,layout`），旧表示缺少新维度记录；若新请求显式携带
   该维度（如 `layout=print`），`hard_block` 禁止映射到旧变体；不带该维度的请求
   仍可读旧，但报告 `vary_contract_previous_generation`。
7. **替换与历史**：同变体新 `200` 继承 `lineage_id`，旧 rep 移入 `history`
   （`replaced_by_new_result`）。此后旧票的迟到 `304` 得到
   `late_304_ignored_history`，不回流。`shared:false` 的 `200` 只向本次等待者交付
   一次正文，并以 `origin_declared_not_shared` 进入历史审计，不进当前共享缓存。
8. **合并重验证**：同 uri、规范化头映射完全一致的 waiting 请求共享一张票；
   full 票可满足任意边界，低 basis 条件票在当前 floors 下覆盖不了时，高要求请求
   拒绝加入（`refused_floor_too_low`），不会被一起盖章。

---

## 4. 重启与值班员核对

状态目录中的 `gateway-state.json` 用临时文件 + `os.replace` 原子写入，包含正文、
每个变体的 `select/vary/etag/versions/ticket/stored_at/stored_boot`、请求与最终响应、
票、编辑 parts 的兑现证据、统计和持久化 id 序列。`restart` 消息与真实进程重启
（之后重新 `inspect` / `stream`）都从该文件恢复。

`inspect --edit <name>` 给出每次成组变更的 part：初始版本、发布时 lag、状态、
兑现 ticket/rep/proof 版本，以及 `refreshed_other_variants`——已经越界的**其它**
变体，明确提示“不能替同 uri 其它语言/变体盖章”。

---

## 5. 代码结构

```
gateway.py                     根入口（文件路径可直接默认 replay）
cachegateway/
  cli.py                       argparse: replay/stream/verdict/inspect/demo/workbench
  model.py                     持久化数据模型、lag_against、规范化函数
  core.py                      Gateway 核心状态机与四类 inspect 报告
  store.py                     原子 JSON 状态 + audit.jsonl
  runner.py                    消息流驱动；restart 走 save→load
  render.py                    中文值班报告渲染
  verdict.py                   稳定的单场景结论 JSON
  synthetic.py                 合成回放目录 + 合成源站（双语/详情/另一地址）
  workbench.py                 LocalWorkbench：按建议 retry、脚本化迟到响应
  demo.py                      端到端演练脚本
  interactive.py               workbench REPL
  replay_support.py            测试/编程辅助
test_scenario_reader.py        原有读取器测试（未改动语义）
test_gateway_examples.py       两个示例场景的 17 项关键事实断言
test_gateway_semantics.py      12 项不变量 + CLI 子进程测试
test_demo_e2e.py               合成演练整组兑现测试
examples/                      输入契约与两个演练资料
```

## 6. 扩展新场景

直接写同样的 JSONL，然后：

```bash
python3 gateway.py your-scenario.jsonl          # 人看
python3 gateway.py verdict your-scenario.jsonl  # 程序核对
```

或在 Python 中：

```python
from cachegateway.replay_support import run_example  # 或 run_messages
from cachegateway.verdict import build_verdict

gw, envelopes = run_messages([...])
print(build_verdict(gw))
```
