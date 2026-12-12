# T249：前端服务器详情页展示作业分配节点

## 分支与目标

- 仓库：`Auto-Gaussian-Frontend`
- 分支：`codex/t249-server-job-nodes`；基于最新 `main`（核查基线 `aa53c4dea4a736042775c84af22a6732d28fc069`），一张任务单一个 PR。
- 目标：在服务器详情页的“运行中”作业表中展示作业具体分配的计算节点（消费后端 `T248` 新增的可选 `nodes` 字段），并保持对无 `nodes` 字段的旧版 `ag-monitor/1` 快照完全向后兼容。
- 资料：`autog_frontend/monitor.py`、`web/src/jobs-data.ts`、`web/src/server-detail.tsx`、`docs/ag-monitor-1.md`、`tests/test_server_monitor.py`、`web/tests/server-page.spec.ts`。
- 跨仓约定：与后端 `T248` 约定 `own.jobs[*].nodes` 与 `cluster.jobs[*].nodes` 为可选字段，取值为 `null` 或非空字符串数组（`list[str]`）。可与 `T248` 并行开发，建议在 `T248` 合并后核对最终字段再合并。

## 允许改动的路径

- `autog_frontend/monitor.py`：在 `validate_monitor()` 的 `job_fields()` 中校验可选字段 `nodes`。
- `web/src/jobs-data.ts`：在 `Job` 类型定义中补充可选字段 `nodes?: string[] | null`。
- `web/src/server-detail.tsx`：在 `jobTable()` 的“运行中”作业表中新增“节点”列。
- `docs/ag-monitor-1.md`：记录可选 `nodes` 字段格式与旧快照兼容说明。
- `tests/test_server_monitor.py`、`web/tests/server-page.spec.ts`（及必要合成 fixture）：补充 Python 校验测试与浏览器展示测试。
- `docs/redesign-tasks/T249-server-job-nodes.md`：纳入本任务单。

## 要做的

1. **后端快照校验（`autog_frontend/monitor.py`）**：
   - 在 `validate_monitor()` 的 `job_fields()` 中增加对可选键 `'nodes'` 的校验：若存在，必须为 `None` 或非空元素均为非空字符串的列表（拒绝空列表、非字符串元素或含空白/空字符串项）。
   - 旧快照缺少 `'nodes'` 键时照常通过校验。
2. **前端类型与展示（`web/src/jobs-data.ts`、`web/src/server-detail.tsx`）**：
   - 在 `Job` 类型补充 `nodes?: string[] | null`。
   - 在 `ServerDetail` 的 `jobTable()` 中，为“运行中”（`running === true`）作业表增加“节点”列（位于“队列”列附近即可）：
     - `j.nodes && j.nodes.length > 0` 时展示 `j.nodes.join(', ')`。
     - 缺省、`null` 或空值时展示 `—`。
   - “排队中”（`running === false`）作业表不强制增加节点列，保持界面紧凑。
   - 不泄露其他用户的 Slurm 作业（保留既有 `scheduler === 'SLURM' ? jobs.filter(j => j.mine) : jobs` 过滤规则）。
3. **文档同步（`docs/ag-monitor-1.md`）**：
   - 补充 `nodes` 字段定义、类型与旧快照回退显示说明。

## 不允许

- 不修改 `autog_frontend/actions.py`、`autog_frontend/autonomy.py` 或任何操作执行逻辑；不新增对 `ag` 的子进程调用。
- 不修改已有 Study/Attempt 文件，不提交真实主机名、节点名、用户名、作业号或研究数据。
- 不破坏无 `nodes` 字段的历史监控快照测试。

## 测试

- Python 离线测试：覆盖 `nodes: ['compute-a']`、`nodes: ['compute-a', 'compute-b']`、`nodes: null`、缺少 `nodes` 键（向后兼容），以及非法类型（如 `nodes: []`、`nodes: [123]`、`nodes: ""`）被 `validate_monitor` 拒绝。
- 前端构建与浏览器测试：首次开 PR 与合并前跑全部 Python 测试、前端构建及全部 Playwright 浏览器测试（使用合成快照验证“运行中”表显示单节点、多节点及无 `nodes` 时显示 `—`）。
- 精确暂存后运行前端仓库敏感扫描器与 `git diff --cached --check`，人工核对 PR 文本与 noreply 提交身份。

## 真实环境验证

- 按前端 `AGENTS.md`，真实环境验证在合并后另行授权，随配套版本部署至开发机与研究机时核对真实监控卡片展示。

## 停止条件

- 发现需要修改范围外文件；与 `T248` 字段口径出现分歧；同一问题修两次仍未解决。

## 合并前审阅与交付

- 需要监督方审阅：是（核对与 `T248` 字段一致性及旧快照兼容）。
- 修改 `AGENTS.md`：无。
- PR 描述第一行：`Task: T249`；写明改动、离线测试与浏览器测试结果、敏感扫描结果。
- 用 `gh pr view <编号> --comments` 读取 `<!-- ag-review head=... -->` 评论，逐条处理并回复；合并由负责人操作。