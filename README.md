# 阶池回游与升鱼闸实验台

用两级池、一个升鱼闸和虚构型别研究离散的换水、鱼群行止与过闸。全部计算在本机进行。参数仅用于教学。需要 Python 3.11+，无需安装第三方库。

## 启动与查询

在仓库根目录执行。`demo` 逐个提交 `fixtures/` 中的合成事件，再审计每个场景。它使用固定事件键，可以在同一库重复运行。

```sh
lab=$(mktemp -d)
python3 -B -m fishway init --db "$lab/demo.sqlite"
python3 -B -m fishway demo --db "$lab/demo.sqlite" > "$lab/demo.json"
python3 -B -m fishway show --db "$lab/demo.sqlite" --scene bypass-open --version 1
python3 -B -m fishway audit --db "$lab/demo.sqlite" --scene power-recovery
python3 -B -m unittest discover -s tests -v
```

独立入口逐个提交 `create` 和 `tick` 文件。替换 `mode`、`scene` 即可运行其他夹具目录。`run` 接收联合事件。

```sh
mode=water
scene=water-reverse
python3 -B -m fishway init --db "$lab/$mode.sqlite"
for event in fixtures/"$mode"/"$scene"/*.json; do
  python3 -B -m fishway "$mode" --db "$lab/$mode.sqlite" --input "$event" || break
done
python3 -B -m fishway audit --db "$lab/$mode.sqlite" --scene "$scene"
```

## 事件格式

每个 UTF-8 输入文件是一个 JSON 对象。`kind` 为 `create` 或 `tick`，`scene` 是场景 ID，`key` 是全数据库唯一的事件键。外部 ID 和型别使用 1–48 位 ASCII 字母、数字、下划线或连字符。初始群 ID 在状态中加 `i:`，动作与合群引用状态中的完整 ID。派生群使用 `e:<事件键>:<split 或 merge>:<本事件办理序号>`，序号从 1 起。重复键、未知字段、浮点、整数位置的布尔值、无效引用及越界值均会被拒绝。

### `create`

公共必填字段还有 `limit`，为 1–10000 拍。业务字段按入口严格选用，下表所列字段均为必填。配置创建后冻结。

| 入口 | `water` 所需水体 | 其他字段 |
| --- | --- | --- |
| `water` | `D,U,W` | `orifice` |
| `fish` | 省略 | `types,groups` |
| `gate` | `C,H,W` | `u_level,types,groups,gate` |
| `run` | `D,U,C,H,W` | `orifice,types,groups,gate` |

`run` 建场还可带可选的 `routing` 分流演练块（见下文「分流演练」）；不带它的旧场景格式与行为完全不变。

| 字段 | 结构与边界 |
| --- | --- |
| `water` | 按水体名索引，每项必填 `{z,A,M,V}`。底标高 `z` 为 ±1000000 dm，截面 `A` 为 1–1000000 dm²，容量 `M` 为 1–1000000 L，实存 `V` 为 0–`M` L。`D/U/C/H/W` 为下池、上池、闸室、高侧、回收池。 |
| `orifice` | `{k,Qmax}`，均为正整数，单位分别为 L/(拍·dm) 和 L/拍。 |
| `types` | 按型别 ID 索引，每项必填 `{Emax,B,a,Ldrift,J,Lcalm,R,Emin}`。`Emax,B,Ldrift,R` 为正，其他可为零。`Lcalm<Ldrift` 且 `Emin<=Emax`。`a` 为体力点/(L/拍)，`Ldrift,Lcalm` 为 L/拍，其余为体力点。 |
| `groups` | 数组，每项必填 `{id,type,position,count,E}`。`id` 互异，`type` 必须已定义。`position` 为 `D/U`，独立闸台只允许 `U`。`count` 为正，期初合计至多 10000 尾，`E` 为 0–`Emax`。允许空数组。 |
| `gate` | `{Tin,Tout,N,F,Vload,Vtop,Pfill,Pdrain}`。容差 `Tin,Tout` 为非负整数 dm。`N` 为正整数尾，`F` 为正整数 L/尾，泵量 `Pfill,Pdrain` 为正整数 L/拍。初始闸室空、带电、`LOAD`，`0<Vload=V_C<Vtop<=M_C`。 |
| `u_level` | 独立闸台的固定 U 水面高程，单位 dm。接受整数或形如 `"13/3"` 的精确分数字符串，取值范围 −1000000 至 2000000，化简后的分母至多 1000000。 |

非负业务整数参数的上界为 1000000。水面高程用精确分数 `h=z+V/A`，输出高程、差值均为整数字符串或最简分数字符串。每拍 1 秒，L/拍的数值也就是该拍平均 L/s。

### `tick`

公共必填字段还有 `version`（提交前的预期版本）和 `tick`（下一拍号）。创建后版本为 0，首拍为 1。有效拍提交后版本加一，闸、游动或合群的业务拒绝也会产生有效拍。下表给出各字段的适用入口和缺省行为。

| 字段 | 适用入口 | 取值与默认值 |
| --- | --- | --- |
| `q` | `fish` | 必填，±1000000 L/拍，正表示 U→D。 |
| `high` | `gate,run` | ±1000000 L；正表示 H→W，负表示 W→H，默认 0。 |
| `bypass` | `water,run` | 0–1000000 L，U→W，默认 0。 |
| `actions` | `fish,run,gate` | `{群ID: 动作}`，每群默认 `HOLD`。可选 `SWIM/REST/HOLD`；独立闸台仅接受 C 中活群的 `REST/HOLD`。 |
| `merge` | `fish,run` | 两个群 ID 的有序数组，或者空数组，默认空。 |
| `power` | `gate,run` | `KEEP/ON/OFF`，默认 `KEEP`。 |
| `action` | `gate,run` | `WAIT/ADMIT/FILL/RELEASE/DRAIN`，默认 `WAIT`。 |
| `route` | `run`（仅演练场） | `river`（入河道）或 `observe`（入留观槽）；演练场每次 `RELEASE` 必填，亦可写 `destination` 或大写/别名。 |

## 拍内顺序与业务规则

1. **高侧调水。** 按请求方向取请求绝对值、源余额、目标余容的最小值。该步骤独立于闸电源。
2. **孔口与旁通。** 在孔口阶段取 `d=h_U−h_D`。头差非零时从高侧向低侧移动 `min(Qmax,floor(k×abs(d)),源余额,目标余容)`，从 U 供水时 `q` 为正，反向为负。等水头或裁剪至零时实流为零。随后旁通取 `min(bypass,V_U,M_W−V_W)`，过账后的 U 水位参与当拍装闸。
3. **鱼群动作及合群。** 以拍首活群位置决定一次动作。U 中 `q>=Ldrift` 优先漂回 D，体力降至 `max(0,E−J)`。D 中 `SWIM` 的成本为 `B+a×max(0,q)`，体力达到成本即上游并扣点，体力不足保持原值。D/U 休息需要 `abs(q)<=Lcalm`；C 休息需要当拍闸请求为 `WAIT`，供电不限。体力恢复至 `min(Emax,E+R)`。两个不同群动作后同在 D 或同在 U 且同型同体力才合群，父群退役，子群继承每尾体力。显式引用不存在、已退役或 `OUT` 群会拒绝整拍。
4. **供电与闸。** 先应用电源设置。`ADMIT` 要求 `LOAD`、通电且入口高差至多 `Tin`。本拍剩余名额为 `max(0,min(N,floor(V_C/F))−闸内尾数)`。按 U 中群 ID 的 ASCII 升序办理。整群保持 ID；部分装闸先派生 C 子群，再派生 U 余群，记两条谱系及一个装载分录。首个成功装载的事件键就是活动批次 ID。
5. **注排与释放。** `FILL` 在 `LOAD/FILLING` 且有鱼时取 `min(Pfill,V_H,Vtop−V_C)`，不足顶位进 `FILLING`，达到则进 `READY`。`RELEASE` 重新比较实存顶位、高侧与闸室水位差 `<=Tout` 及每群 `E>=Emin`；通过后只把闸内各群移至 `OUT`，关闭批次并进 `RESET`。`DRAIN` 在 `RESET` 取 `min(Pdrain,V_C−Vload,M_W−V_W)`，达到装载水量才回 `LOAD`。失电停办四种闸动作，`WAIT` 保持闸阶段；其他适用阶段继续。复电拍可以立即按实存量操作。

## 回执、分录与理由码

| 返回字段 | 含义 |
| --- | --- |
| `scene,mode,version,tick,code` | 场景、入口、状态版本、拍号和 `CREATED/COMMITTED`。创建拍号为 0。 |
| `stages.high/orifice/bypass` | 适用水阶段的 `request,actual,before,after,limits,binding,code`；转移具有 `source,target`，高侧有 `signed_request`，孔口有 `levels,head,q`。 |
| `stages.fish` | 按群 ID 索引的 `actions`，每项含请求、原因及前后位置和体力。视情况给出阈值、恢复、损失和成本。`fish` 模式给出 `q`，`fish/run` 有 `merge`。 |
| `stages.gate` | `request,power_request,before,after,balances_before,balances_after,batch,actual,code,blocks`。装载、释放量为尾，注排为 L，`WAIT` 为零。适用时附水位依据、剩余容量、低体力群、转移、装载或释放明细。`RELEASE` 给出全部适用阻断。 |
| `state,totals` | 模式适用的 `water,groups,gate,batches` 状态及总水量、各位置未退役尾数，含 `OUT`。闸批次保留已装、已放和开闭状态。 |
| `show` 扩展字段 | `config,event,key,ledger`，适用时附截至查询版本的 `lineage`。省略 `--version` 查询最新。 |
| `audit` | `AUDIT_OK`、`versions_checked` 和 `totals`，或 `AUDIT_DIFFERENCE` 及首个异常的 `version,entity,field`。 |

| 类别 | 稳定原因码 |
| --- | --- |
| 水决定 | `OK` 满足量，`CLIPPED` 受限，`NO_REQUEST` 零请求，`EQUAL_HEAD` 等水头。`binding` 列出达到最小量的 `SOURCE_STOCK/TARGET_SPACE/HEAD_LIMIT/TOP_VOLUME/LOAD_VOLUME`，包括并列限制。 |
| 群动作 | `HOLD` 保持，`DRIFT` 漂回，`SWAM` 逆游成功，`LOW_SWIM_ENERGY` 体力不足，`SWIM_POSITION` 位置不适用，`RESTED` 恢复，`NOT_CALM` 不够平静，`CHAMBER_BUSY` 闸请求非静置。 |
| 合群 | `NO_MERGE` 无请求，`MERGED` 合并，`MERGE_SAME_GROUP/MERGE_POSITION/MERGE_TYPE/MERGE_ENERGY` 分别表示候选重复、位置、型别或体力不合。 |
| 装闸 | `ADMITTED` 已装，`ADMIT_PHASE/INLET_LEVEL/NO_CAPACITY/NO_CANDIDATES` 表示阶段、入口水位、实存容量或候选受阻。 |
| 注排 | `FILLED/DRAINED` 有实量，`FILL_PHASE/DRAIN_PHASE` 阶段不符，`EMPTY_CHAMBER` 闸内无鱼，`NO_SUPPLY` 缺供，`RECOVERY_FULL` W 无余容。 |
| 释放 | `RELEASED` 已释放，`RELEASE_PHASE/NOT_TOP_VOLUME/OUTLET_LEVEL/LOW_RELEASE_ENERGY` 分别表示就绪阶段、闸室顶位水量、出口水位或体力受阻。 |
| 分流演练 | `MARK_LIMIT` 拟入河批次与已入河群在同一可行分配下的累计标记上界超过 `mark_limit`；`OBSERVE_CAPACITY` 留观槽实际空位不足整批；`ROUTE_REQUIRED` 演练场 `RELEASE` 未指定去向；`TOO_MANY_CHOICES` 试排单选择处超过 12。阻断时鱼仍在闸内、批次仍开，当拍水阶段已过账的调水照常提交。 |
| 电源 | `POWER_OFF` 动作失电，`WAIT` 静置。 |
| 输入与版本 | `ARGUMENT_ERROR/INPUT_FILE_ERROR/INVALID_INPUT/INVALID_NUMBER/DUPLICATE_FIELD` 为参数或文件错误；`GROUP_UNAVAILABLE/CONTROL_POSITION` 为群引用或控制位置错误；`EVENT_CONFLICT/SCENE_EXISTS/SCENE_NOT_FOUND/MODE_MISMATCH/VERSION_CONFLICT/VERSION_NOT_FOUND/TICK_CONFLICT/TICK_LIMIT` 为幂等、场景、版本或拍号错误。 |
| 存储 | `STORAGE_ERROR` 携带详情，包括未知 SQLite 模式版本；`AUDIT_DIFFERENCE` 携带复算差异位置。 |

程序向标准输出写 UTF-8 JSON，正常退出 0，输入和版本错误退出 2，存储或审计异常退出 3。`init` 创建版本 1 数据库，已是版本 1 时可重复执行。`BEGIN IMMEDIATE` 内先查全库事件键。入口名、键排序后的紧凑 JSON 和原有数组顺序构成载荷。同键同文重放原回执，同键异文拒绝。写阶段、实体版本与回执一起提交。中断在提交前回滚，提交后回执丢失可用原键取回。

SQLite 存储场景和事件版本、水体和水量分录、鱼群和动作分录及派生边、闸状态和批次及装放分录。当前版本从这些状态实体读入以推进下一拍。`show` 和 `audit` 以只读事务读取快照。复算从创建事件开始逐拍调用同一规则，并逐版本比较实体、分录、配置和回执，检查生效水量、存活尾数和批次守恒。

## 分流演练（可选，仅 `run`）

标记鱼只是这项合成演练的记账层，与鱼种、体力和水力无关。建场时在 `run` 创建事件里加一个 `routing` 块（也接受 `drill` 或等价的扁平字段与别名）：

```json
"routing": {
  "marked": {"a": 1, "b": 0},
  "mark_limit": 1,
  "observe_capacity": 2
}
```

- `marked` 按**起始群原始 ID** 给出每群确切的标记尾数（`0 <= 标记数 <= 群 count`）；`i:` 前缀亦可。
- `mark_limit` 是整场允许进入河道的标记鱼尾数上限，可为 `0`。
- `observe_capacity` 是留观槽总容量（尾）。

不带该块的旧场景不走任何演练代码路径，回执、状态与 `audit` 格式保持原样。

### 标记分配与累计上界

合群后子群继承两父群标记数之和（确切）；按闸容拆群时，两支各自的尾数给出其标记数上下界，且两支标记数之和必须等于母群标记数。之后再合并、再拆分都继续服从这条谱系守恒。`fishway/routing.py` 把整条派生谱系建成标记流网络（根为各起始群的确切供应，谱系边容量取两端尾数的较小值，当前群为汇边），用整数最大流求：**所有已入河群加上本次拟入河的在闸群，在同一种可行分配下合计最多有几尾标记鱼**。这是联合最优，不是各批上界相加——同一尾标记鱼不会被算两次；也不能随手挑一组恰好过额度的分配开闸。

每次演练场 `RELEASE` 都用 `route` 指定**整个在闸批次**的去向，两类去向都先过既有的供电、闸相、顶水量、出口水位和体力检查：

- `route="river"`：物理检查通过后计算上述累计上界 `cumulative_upper`；只有 `cumulative_upper <= mark_limit` 才把整批移到 `OUT`（入河），否则回执 `stages.gate.code="MARK_LIMIT"`、`blocks` 含 `MARK_LIMIT`，并在 `stages.gate.routing` 给出上界与额度。鱼仍在闸内、批次仍 `OPEN`、闸相仍 `READY`；该拍是有效版本，水阶段已实际过账的调水（高侧/孔口/旁通）照常记账。
- `route="observe"`：要求留观槽有容纳整批的实际空位（`observe_capacity - 已占用 >= 批尾数`）。成功后整批移到新位置 `O`（留观槽），占用槽位且不计入入河；空位不足时回执 `OBSERVE_CAPACITY` 并给出 `observation_free/requested`，鱼与批次同样保留。
- 成功交接后批次整批关闭一次，闸室照常进入 `RESET`，随后按原规则排水两拍回 `LOAD`。前一次去向、槽占用、入河尾数与累计上界都写入版本化的 `routing_state` 账本；重开库、排水、装下一批后继续生效。
- `show --scene X [--version V]` 在原回执之外附 `routing` 视图：`river.fish/groups/batches/decisions` 与 `observation.occupied/capacity/groups/batches`，每条 `RELEASE` 裁决都留有 `destination、cumulative_upper、mark_limit、accepted` 记录；`audit` 从原始创建与拍事件逐拍复算该账本并比对。

### 只读试排 `rehearse`

值班员可在办件前从库中**指定版本**做只读试排，输入一份按拍排列的操作单（JSON 对象， tick 数组放在 `ticks`/`events`/`operations`/`sheet` 之一，或直接是数组）：

```sh
python3 -B -m fishway rehearse --db "$lab/drill.sqlite" --scene mix --version 0 \
  --input sheet.json
```

水请求（`high/bypass`）与不参与选择的动作（`action/power/actions` 及固定 `merge`、固定 `route`）照填；选择处最多十二处，每处是二元取舍：

- 并群选择：该拍带 `merge: ["i:a","i:b"]` 且 `"merge_choice": true`（或 `merge` 为 `{"pair":[...],"choice":true}`、`merge_choice` 直接给二元数组）。枚举「照单并群」与「暂不并群」。
- 去向选择：`RELEASE` 拍带 `"route_choice": true`（或 `destination_choice`、`route: {"choice": true}`）。枚举「整批入河」与「整批入槽」。

试排对每个选择组合在基版本状态的深拷贝上走**同一套 `engine.advance` 规则**（水量、闸况、群关系、路由裁决逐拍重新计算），不是拼接单批回执。只有能按原拍序办完的安排才保留：要求 `ADMIT/FILL/DRAIN/RELEASE` 各自成功（`ADMITTED/FILLED/DRAINED/RELEASED`）、照单并群必须 `MERGED`；失败的装载、泵送、放鱼不能靠跳过来交差；正规分段注排水允许多拍完成（每拍有实量即可）。留观槽容量会在整条序列上累计约束，两次都入槽的方案会因第二次 `OBSERVE_CAPACITY` 被剔除。

输出 `arrangements` 是按 `(入河总尾数 river, 累计标记上界 mark_upper)` 的互不支配前沿：同鱼数只留上界最低者，同上界只留入河更多者，相同目标对只保留枚举序最前（默认主选项在前）的一份代表单。每项附 `sheet`——一组带合法 `key/version/tick`、可直接按基版本顺序逐拍提交的完整 tick 事件；以及 `choices`（每处取舍）和 `decisions`（逐次裁决）。顶层还有 `choices、paths_total、paths_feasible`。`rehearsal/plan/trial` 是同一命令的别名。

验收数据（沿用 `fixtures/run/outlet-level/00.json` 的水体与闸参数；`a` 为 1 尾标记、`b` 为 4 尾无标记，槽容 2、额度 1）的八拍单（第 1 拍并群选择，第 3、8 拍去向选择；第 7 拍第二次注水同拍 `high=-4` 把回收池 4 L 调回高位池）恰好给出两个前沿结果：

1. 第 1 拍并群、两批都入河：`river=4, mark_upper=1, observation=0`（混群后唯一标记可能落在任一批，但两批合计的联合上界仍是一）。
2. 保留 `a、b` 原群、第一批（确知带标记的 `a` 加一尾 `b`）整批入留观槽、第二批（全是 `b` 系无标记鱼）入河：`river=2, mark_upper=0, observation=2`，为后续入河批次留着完整额度。

把方案 1 的操作单实际分两批提交（中间重开库），两批各自的裁决上界都是一，第二次 `RELEASE` 后累计入河 4 尾、累计上界仍为一。另把 `mark_limit` 设为 0：混群第一批请求入河时即使水位、体力全合格也会被 `MARK_LIMIT` 挡在闸内两尾；改送留观槽完成交接并排水复位后，第二批再请求入槽会得到 `OBSERVE_CAPACITY`（槽已满 2 尾）。这些流程由 `tests/test_routing.py` 以标准库 `unittest` 固化，并通过保存版本核对去向、批次、余额与 `audit` 复算。

## 离线示例结果

以下端点已用独立算术脚本逐项与正式 CLI 输出对照。水体元组按表中所示顺序，单位 L。

| 场景 | 检查结果 |
| --- | --- |
| `water-reverse`、`water-full`、`water-equal` | `D,U,W` 分别为 `(4,6,0)`、`(5,5,20)`、`(4,4,0)`。`q` 分别为 `−2,+3,0`，满 W 的旁通实量为 0。 |
| `fish-calm`、`fish-fast`、`fish-drift` | 分别在 `q=0,−2,+3` 时得休息至 E=5、保持 E=4、由 U 漂回 D 且 E=3；每场均为 2 尾。 |
| `bypass-open` | `q=+3`，旁通为 2，`D,U,C,H,W=(5,3,3,10,2)`，总量 23。耗 4 点后 E=0，装闸拆出 C、U 各 1 尾。 |
| `bypass-closed` | 同样耗 4 点且 `q=+3`，`D,U,C,H,W=(5,5,3,10,0)`。入口差 2 dm，U 仍有 2 尾、E=0。 |
| `bypass-tired` | 水量与 `bypass-open` 一致，E=3 低于成本 4，D 有 2 尾，闸无候选。 |
| `gate-level`、`outlet-level` | 拍 1 装 2 尾，拍 2 实注 4，`C=H=8`，拍 3 放 2 尾，U 始终留 3 尾。独立闸台总水量 16，联合总量 24。 |
| `gate-ebb`、`outlet-ebb` | 拍 3 退水后 `C,H,W=(8,5,3)`，出口差 3 dm，放鱼 0，保留闸内 2 尾；拍 4 回水至 `(8,8,0)`，放 2 尾，U 仍有 3 尾。 |
| `power-recovery` | 拍 2 注水后 `(C,H,W)=(6,10,0)`，拍 3 停电保持该量和闸内 2 尾；拍 4 复电实注 2 至 `(8,8,0)`，拍 5 放 2 尾，拍 6 实排 2 至 `(6,8,2)`，维持 `RESET`，总水量 24。测试在拍 4 写入水分录后注入故障，重开仍是版本 3，原事件键可续做。 |
| `gate-drain-full` | 拍 4 排水实量 0，`C,H,W=(8,8,20)`，保留 `RESET`。拍 5、6 每次先挪出 W 的 2 L，再实排 2 L，最终 `(4,12,20)`、`LOAD`，总量 36。 |
