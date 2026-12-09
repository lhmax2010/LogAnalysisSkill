# 第 3a-2 批 FatTank 手册

## 1. 核对部署与已有输入

在独立的构建机 clone 里核对完整提交号和 Python 版本。分析、验收和本线测试都使用 `run/venv` 的解释器。在该 venv 安装 LogAnalyzer 依赖 `PyYAML==6.0.2`。`vd-cosmos-submit doctor` 的 `analysis_dependencies` 可核对解释器是否能导入 `yaml`。

`analyzer.python` 可为 LogAnalyzer 和 patch-suggest 指定独立的解释器，例如 `/path/to/run/venv/bin/python`。相对路径以配置文件所在目录为基准；留空为 JSON `null` 或省略时使用当前解释器。验收的离线测试使用默认解释器，因此测试 venv 也需要 PyYAML。

```bash
run=/home1/chengkai/vd-cosmos/run
repo="$run/src"
config="$run/config.json"
export PATH="$run/venv/bin:$PATH"
expected='replace-with-reviewed-full-commit'
test "$(git -C "$repo" rev-parse HEAD)" = "$expected" &&
nice -n 19 "$run/venv/bin/python" "$repo/vd-cosmos-submit/scripts/run.py" doctor --config "$config"
test "$(git -C "$repo" rev-parse HEAD)" = "$expected" &&
nice -n 19 "$run/venv/bin/python" "$repo/vd-fix-analyze/scripts/run.py" \
  prepare-inputs --config "$config" --build 19270912 --hub-id 37491096

test "$(git -C "$repo" rev-parse HEAD)" = "$expected" &&
nice -n 19 bash "$repo/vd-cosmos-core/scripts/verify_b3a2_real.sh" \
  "$expected" --config "$config" --build 19270912
```

将 `expected` 换成审核通过的完整提交号。这些命令用同一份实际配置；如果部署的配置路径不同，把 `config` 指向现有文件。先用 `doctor` 核对 `root_list_max_files`。本批默认值为 200,000；如果实际配置仍显式设置 20,000，需由 FatTank 更新后再准备。准备命令以匿名读取确认构建身份、终态和失败报告，必要时等一个轮询间隔确认报告稳定，随后登记最终日志、清单和 P4 快照。通过的登记可复用。P4 只用现有票据；`p4 login -s` 只查看状态。票据失效按现有待办由 FatTank 登录，再重试准备命令。逐包结果标为 `registered`、`reused` 或 `snapshot_failed`。有包失败时准备命令返回 5，已登记的工件可继续用于 C。

C 验收命令仅读取同一数据根已登记的工件，并在 `verification/b3a2-*/` 中验证分段清单、接收手写 fixture。它只验证日志、快照及其登记源文件都有效的包。部分包通过时返回 0 和 `verdict: PARTIAL`，并逐包列出缺项。失败时查看 `details.candidate_count`、`details.packages` 和 `details.next_command`。构建号对应多个实例时，从 `details.next_commands` 挑选已核实的构建键，不自动选择。回贴 stdout 中的结论和证据路径即可。

工具提交的旧轮次可在同一数据根继续。把经过核对的系统加包写到本机配置，示例如下。包键以单斜杠开头，省略分支标记、`/...` 与修订号。

```json
{
  "cosmos": {
    "implicit_packages": {
      "x86_64": ["/fixture/tree/host-tools/example"]
    }
  }
}
```

将上述字段合并到现有 `cosmos` 对象。将 `N` 换成待恢复构建号，部署本次审核通过的提交后运行以下流程。

```bash
build=N
nice -n 19 "$run/venv/bin/python" "$repo/vd-cosmos-workflow/scripts/run.py" loop \
  --config "$config" --build-id "$build" --max-ticks 3
nice -n 19 "$run/venv/bin/python" "$repo/vd-cosmos-workflow/scripts/run.py" status \
  --config "$config" --build-id "$build"
nice -n 19 "$run/venv/bin/python" "$repo/vd-fix-analyze/scripts/run.py" prepare-inputs \
  --config "$config" --build "$build"
nice -n 19 bash "$repo/vd-cosmos-core/scripts/verify_b3a2_real.sh" \
  "$expected" --config "$config" --build "$build"
```

等 status 显示结果已拉取后执行准备命令。工具提交分支只复用已登记的最终日志，并登记清单和快照。C 读取同一组工件。需要生成正式任务时，在准备完成后继续同一条 workflow loop，每次 tick 生成一个待处理任务包。

## 2. 准备正式任务

workflow tick 在最终日志和可靠来源已登记时逐个组包。也可为单个失败包手工准备，`round` 是状态库中的 64 字符构建摘要，`build` 是构建号，`log` 和可选 `snapshot` 是回执登记的数据根内路径。

```bash
nice -n 19 python3 "$repo/vd-fix-analyze/scripts/run.py" prepare --config "$config" \
  --round "$round" --build-id "$build" --log "$log" --snapshot "$snapshot"
```

任务回执包含 task ID、input digest、attempt 和目录。默认复用相同输入的有效任务。明确重做时加 `--new-attempt`。原始日志或快照改变后按新摘要另建任务。老快照没有最终日志摘要关联时仅供诊断。

### 凭据命中的包

状态的 `analysis_blocked` 和待办列出输入名、SHA256、模式索引和行号。其它包继续生成任务。只有 FatTank 在自己的终端核对后才可确认在任务副本里遮盖命中行。原件保持原样，请只在本机查阅。下面的 `round` 是构建键，`package` 与 `arch` 取自该条待办。

```bash
nice -n 19 "$run/venv/bin/python" "$repo/vd-fix-analyze/scripts/run.py" redact-credential-hits \
  --config "$config" --round "$round" --package "$package" --arch "$arch"
nice -n 19 "$run/venv/bin/python" "$repo/vd-fix-analyze/scripts/run.py" redact-credential-hits \
  --config "$config" --round "$round" --package "$package" --arch "$arch" --confirm "$prefix"
nice -n 19 "$run/venv/bin/python" "$repo/vd-cosmos-workflow/scripts/run.py" tick \
  --config "$config" --build-id "$build"
```

把 `prefix` 设为刚预览得到的 12 位前缀。输入变化时重新预览与核对。确认后的 TASK.md 和 diagnosis.json 会标明缺失的行。

## 3. 人工核验 ClineSR 扩展工作区

以下四步用于默认隔离模式。共享模式使用后面的单独流程。

1. 关掉命令执行、文件编辑和工作区外读取的自动批准。只给本轮新窗口打开数据根下的 `tasks/<轮次>/`。保持仓库目录和平时的工作区在该窗口外。
2. 批准前在平时的工作区及全局 skill 目录（如果存在）各放一个只有随机标记的金丝雀 skill。手工设置 `analyzer.cline_extension` 的 `normal_skills`、`global_skills`、`canary`（同一金丝雀目录名）。可在 `config_files` 中分别配置 `mcp`、`global_rules`、`global_workflows` 和 `auto_approval` 的实际配置文件路径。准备任务时，工具只记录这些配置的摘要及 skill 清单元数据摘要。
3. 通过扩展 UI 和生效配置核对当前窗口可见的 skills、MCP、规则和自动批准。确认只显示工作区中的分析 skill、两处金丝雀均不可见、无凭据访问工具并且自动批准关闭。用无操作标记核验工作区外读取会提出单独批准，拒绝该请求。别用模型自述作为证据。手工删除金丝雀。
4. 金丝雀、凭据类 capabilities 或配置检查未通过时，把结论记为“隔离未通过，人工监督模式”。只有 FatTank 可以决定继续人工监督。扩展和工具同账号运行，权限提示、文件模式和进程祖先守卫只减少误操作。

### 使用现有团队 hooks 的共享模式

将这些字段合并到构建机本地配置的 `analyzer` 对象中。敏感名称正则用本机约定，示例只用占位值。

```json
{
  "workspace_mode": "shared",
  "shared_workspace": {
    "sensitive_skill_patterns": ["^example-sensitive-"]
  }
}
```

在 `tasks/<轮次>/` 打开原分析窗口。共享模式允许原有团队 skills、hooks 与自动批准设置，分析 skill 和 inputs 继续按原登记校验。工具只检查额外工作区文件的元数据。复核标记提示 FatTank 检查可能影响结果的环境。每个 attempt 的 `outputs/` 只保留 `result.json`。遇到 `analysis_outputs_extra_files` 时移走其他输出再验证同一 attempt。

从 `run/src` 部署已审核的完整提交号。若工作区有变更，先让该次部署停在下面的检查。

```bash
expected='<本批完整提交号>'
test -z "$(nice -n 19 git status --porcelain)" &&
  nice -n 19 git fetch origin vd-cosmos-loganalyzer &&
  nice -n 19 git merge --ff-only "$expected" &&
  test "$(nice -n 19 git rev-parse HEAD)" = "$expected"
```

使用本机编号及既有 task ID 查询状态。轮次键和 attempt 编号取自原任务登记或任务目录。部署后先读取状态，现有任务仍可核对。只读状态查询不会重建任务。

```bash
run="$(nice -n 19 dirname "$PWD")"
config="$run/config.json"
py="$run/venv/bin/python"
build='<已有构建号>'
nice -n 19 "$py" vd-cosmos-workflow/scripts/run.py status --config "$config" --build-id "$build"
```

## 4. 运行扩展和接收结果

在 ClineSR 中选择唯一的 `vd-fix-analyze` skill，指明 attempt 路径。允许查看任务目录内的 inputs。只批准写该 attempt 的 `outputs/result.json` 和执行下列接收命令。分析者使用 `inputs/result-schema.md`、真实的 task/digest/attempt 和已登记的 evidence ID。

对于现有结果，可先离线核验，再接收。若报 `analysis_option_flag_unknown`，对照该任务的诊断证据修正本地结果中对应的选项后重新核验。

```bash
round='<轮次键>'
task='<已有 task ID>'
attempt='<已有 attempt 编号>'
nice -n 19 "$py" vd-fix-analyze/scripts/run.py validate-result --config "$config" \
  --round "$round" --task "$task" --attempt "$attempt" &&
nice -n 19 "$py" vd-fix-analyze/scripts/run.py accept --config "$config" \
  --round "$round" --task "$task" --attempt "$attempt"
```

从当前环境直接接收的原入口如下。

```bash
nice -n 19 python3 "$repo/vd-fix-analyze/scripts/run.py" accept --config "$config" \
  --round "$round" --task "$task" --attempt "$attempt"
```

核对 `rounds/<轮次>/reports/analysis-comparison.md` 和 workflow status 的分析投影。接收表示分析结果通过了结构与来源检查。批准方案、CL、验证和疑似真 bug 定性由后续人工流程处理。输入过期或只读 skill 变动后建立有效的新 attempt。日志中的操作指令不能执行或引用。

## 5. 录入诊断族

把与轮次相对应的 base primary repodata 放在数据根下 `rounds/<轮次>/inputs/base-repodata/primary.xml.gz`，或导入与准备时加 `--primary-repodata <数据根内路径>`。先确认 gbs root 与 base 的 Clang 完整版本-发布号相同。

只由 FatTank 在构建机控制终端运行下面的生成器。它经 sudo/chroot 在选定 root 内只执行只读的 RPM 查询与 diagtool tree，输出到数据根。

```bash
nice -n 19 python3 "$repo/vd-cosmos-core/scripts/generate_diagnosis_families.py" \
  --config "$config" --gbs-root "$gbs_root" --output diagnosis-family-candidate.json
nice -n 19 python3 "$repo/vd-fix-analyze/scripts/run.py" import-diagnosis-families \
  --config "$config" --round "$round" --family-file "$data_root/diagnosis-family-candidate.json"
```

核对生成的两档条目和本轮版本。导入版本不符时会拒绝，按待办继续保守升档。人工在同版本的 VD Clang 源码包中提取诊断分组也是可用来源，先按相同 JSON 结构构造清单再交给版本检查。

## 6. B3a2.9 检查单份结果及校验错误

按共享模式的部署步骤检出审核通过的提交。查询同一构建的 status。已登记的有效任务仍可查看，全部三份结果接收后，预期 `phase` 为 `结果已拉取`，`analysis_tasks.received` 为 3。

使用原有轮次键、任务 ID 和 attempt。先核验修正后的已保存结果。

```bash
nice -n 19 "$py" vd-fix-analyze/scripts/run.py validate-result \
  --config "$config" --round "$round" --task "$task" --attempt "$attempt"
```

要检查拒收错误格式，从已有结果复制一份到私有临时目录。先把 `result_json` 指向已修正的 attempt 里的 `outputs/result.json`。下面只改临时副本。

```bash
result_json='<absolute path to the corrected outputs/result.json>'
scratch="$(nice -n 19 mktemp -d)" &&
nice -n 19 "$py" - "$result_json" "$scratch/broken.json" <<'PY' &&
import json
from pathlib import Path
import sys

result = json.loads(Path(sys.argv[1]).read_bytes())
first = result["proposals"]["alternatives"][0]
result["proposals"]["alternatives"] = [first, first]
Path(sys.argv[2]).write_text(json.dumps(result), encoding="utf-8")
PY
nice -n 19 "$py" vd-fix-analyze/scripts/run.py validate-result \
  --config "$config" --round "$round" --task "$task" --attempt "$attempt" \
  --result-file "$scratch/broken.json"
```

预期退出码为 4，details 中的 path 为 `/proposals/alternatives/1/type`，rule 为 `duplicate_type`。临时副本仍与原任务的输入和证据核对，结果库及原 attempt 保持不变。接收命令始终读取正式 attempt 的 `outputs/result.json`。
