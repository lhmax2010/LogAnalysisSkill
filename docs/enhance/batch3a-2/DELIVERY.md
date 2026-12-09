# 第 3a-2 批交付记录

## C1 任务包、证据清单、适配层

| HLD | 实现 | 测试 |
|---|---|---|
| §6.1 第 2 条 | `analysis_tools.py` 调用已有 LogAnalyzer JSON 接口，保留原始路径，编译器/Werror 才调用 patch-suggest。阶段与命令线索分别记录。 | `test_actual_adapter_preserves_path_and_uses_patch_context_only_for_compiler` |
| §6.1 第 3–5 条、§4.5、§9.2 | `task_package.py` 核对状态库日志与快照凭据，记录整文件覆盖的原始字节区间及摘要，按种类标段；历史工件与登记状态分离，只读输入，有限重试。团队规则用冻结 HLD 附录 A，R08 骨架由本线生成。 | 上述测试及 `test_attempt_limit_and_tampered_input`、`test_wrong_build_and_unregistered_raw_log_refused` |

- B3a2-Q01 assumed: 没有显式最终日志摘要关联的历史快照保留为诊断材料；不据此产生可编辑来源。新快照登记日志摘要，精确匹配才沿用可编辑标记。
- B3a2-Q02 assumed: 任务包的自由文本只作为参考；工具事实只能引用经登记的包与通知字段或已核验字节切片。备选工具输出和分析结论不得升格为工具事实。

## C2 结果接收与修改守卫

| HLD | 实现 | 测试 |
|---|---|---|
| §6.2–§6.3、§9.2 | `analysis_result.py` 校验封闭 schema、证据 ID、当前 attempt 和输入、拒绝重复接收，凭据及注入文字只留拒绝原因。 | `test_receive_once_without_authorization_events`、`test_extra_duplicate_truncated_size_and_foreign_evidence_fail`、`test_injection_and_symlink_rejected_without_echo`、`test_changed_final_log_expires_prior_attempt` |
| §7.5 / 附录 A R08、R28 | 只接收登记的可编辑原文片段；生成 edit spec、调用现有 formatter 验证候选补丁；R08 检查 spec，R28 检查已人工定性的真 bug，不把 AI 的 false 当裁决。 | `test_repair_formats_checked_candidate_without_modifying_snapshot`、`test_r08_and_r28_reject_unsafe_or_unconfirmed_edits`、`test_edits_only_on_exact_editable_sources` |

- B3a2-Q03 assumed: 无案例检索阶段的 `knowledge_refs` 必须为空；带未知位置或不唯一原文的候选修改一律拒收。
- B3a2-Q04 assumed: 已人工定性的真 bug 才触发 R28 拒收；结果里 AI 的是/否均无裁决权限。待定性和位置粒度在 C3 接入。

## C3 诊断族、位置与方案对比

| HLD | 实现 | 测试 |
|---|---|---|
| §6.3 诊断族、位置, §11 | `diagnosis.py` 只从编译诊断行提取规范化选项，逐位置登记上下文摘要；按 base primary repodata 的完整 Clang 版本-发布号导入清单。缺版本或清单时告警，未知的强制档子标志临时升档。 | `test_version_release_exact_match_and_prefix_only_upgrades` |
| §6.3、§9.8 | `analysis_result.py` 按位置的人工定性与数据摘要计算状态；`analysis_comparison.py` 分列 AI 主张、批准、实际 CL 与验证。 | `test_comparison_table_labeling_and_escaped_text` |

- B3a2-Q05 assumed: 本批无 base 仓库下载或源码包下载；精确的已获取 primary repodata 放入轮次输入（也可用 `--primary-repodata` 指定数据根下的同份文件），缺失时标未核实并开启临时升档。没有运行 sudo、chroot 或真实 diagtool。
- B3a2-Q06 assumed: R28 的已定性真 bug 在一个包内保守拦截选项类候选；不同输入的所有定性重新判定。人工写定性命令仍属 3a-3。

## C4 工作区、命令守卫、待办与 tick

| HLD | 实现 | 测试 |
|---|---|---|
| §6.4、§4.5 | `analysis_workspace.py` 安装并登记只读独立 skill，登记可选金丝雀与全局配置摘要。接收时拒绝目录变化、额外 skill 和摘要变化，作废旧 attempt。 | `test_sealed_skill_and_modified_skill_permanently_invalidate_attempt`、`test_canary_inventory_does_not_open_existing_skill_files` |
| §6.4、§0.5 | 人工/外部写命令和 submit lookup 走进程祖先检查。接收器仍只追加分析收/拒事件。 | `test_human_ancestor_guard_is_applied_before_prompt` 和已有 non-TTY/伪进程表测试 |
| §6.4、§9.2 | tick 从当前最终日志与已登记快照生成一个任务；投影与读取阶段分列；登记独立的待分析任务数，分析接收后清掉已处理的提醒。 | `test_tick_projects_tasks_and_accepted_results_and_updates_inbox` |

- B3a2-Q07 assumed: 扩展模式由 FatTank 负责监督，生成器只记录可复核的金丝雀存在性、清单摘要和配置摘要，默认隔离未验证。已有 round 的分析 skill 与登记不符时拒绝使用；不自动覆盖、放开目录或启用自动批准。
- B3a2-Q08 assumed: tick 只消费已下载并验证的最终日志和已登记快照，不自动做新 P4 读取。跨包转交只关联已有可信任务；目标尚无可信输入时另列待办，不从分析者的文本制造目标快照。

## C5 构建机分析验证及 FatTank 手册

| HLD | 实现 | 测试 |
|---|---|---|
| §6.1–§6.4、§11 | `verify_b3a2_real.sh`/.py 核对 HEAD，读取原状态库文件的稳定副本，把已下载、已登记工件复制到隔离位置，验证所有分段清单，并接收一个手写 fixture。 | `test_verifier_copies_existing_inputs_and_only_accepts_fixture_in_scratch`、`test_missing_snapshot_refuses_without_fetch`、`test_wrapper_refuses_wrong_head_before_loading_config` |

- B3a2-Q09 assumed: 验证器找不到唯一构建、已登记的完整失败日志或匹配快照就停止，不进行任何补拉、P4 或浏览器操作。fixture 回执不会进入正式轮次投影。
- B3a2-Q10 assumed: 接收时只核对实际登记任务的 SHA256；外部扩展提供的 prompt 摘要属于来源声明，工具本身未看到该模型会话。金丝雀与 ClineSR 实际演练由 FatTank 现场复核。

- B3a2-Q11 assumed: 已确认真 bug 的修改须在真实新增注释中写 `PLEASE CHECK` 与有值的 Before / Why（也可用“原来 / 原因”）；语义仍由人工核实。替换的快照与新最终日志一样使输入过期，无需等到新任务生成。

运行命令及监督步骤见 [FATTANK-3A2-MANUAL.md](FATTANK-3A2-MANUAL.md)。每个检查点两套 unittest、导入合同、静态检查及凭据预检在 `evidence-c1/` 至 `evidence-c5/`。每个目录的 `test-summary.json` 登记日志路径与 SHA256。真实构建验证未由本机执行。

## B3a2.1 构建机 v12 复测修补

`e7bdf9b` 的构建机 Python 3.10.12 缺少 `_lzma`。诊断模块在 CLI 启动时导入该扩展，A/B1/B2 在合同阶段退出 5，C 在模块加载时退出 1。

- repodata 解码器按后缀载入所需模块。常规输入继续用 `.gz`；读取 `.xz` 而 LZMA 不可用时退出 6，并带待办 `use the .gz repodata or a Python built with liblzma`。BZip2 缺失也有独立待办。SQLite、TLS、文件锁和浏览器子进程的可选扩展在操作边界处理。
- 合同失败记录 `stage`、`command`、`exception_type` 和通过凭据预检的 `first_line`。`doctor.optional_stdlib` 报告 `lzma`、`bz2`、`sqlite3`、`ssl` 能否实际导入。
- `run_tests.sh` 先执行标准套件，再禁用 `_lzma` 和 `_bz2` 执行完整套件。测试也向每一个 CLI 合同子进程传入禁用扩展的钩子。详细输出和摘要见 `evidence-b3a21/`。

## B3a2.2 构建机 v13 复测修补

构建机 v13 的两版 Python 均通过 78 项导入冒烟检查。A 离线套件的实际 LogAnalyzer 用例因检查 venv 缺少 PyYAML 失败。

- 子进程只在内存保留 4 KiB stderr 和截断边界标记。非零退出记录 `exit_code`；保留段通过凭据检查后才附上最后一条完整诊断 `stderr_last_line`。
- LogAnalyzer 先用实际选中的解释器检查 `yaml` 导入；缺失时退出 6、报告模块名并提示在分析 venv 安装 `PyYAML==6.0.2`。`doctor.analysis_dependencies` 汇报同一检查。
- `analyzer.python` 在载入配置时核对可执行文件路径并保留 venv 链接。配置加载只验证路径；运行前的模块检查验证解释器及其环境。LogAnalyzer 与 patch-suggest 的上下文和格式化共用该设置。
- 标准和 minimal Python 套件的日志、SHA256 及凭据预检见 `evidence-b3a22/`。

## B3a2.3 构建机 v14 跟进

设计方报告 `29753dd` 配合 PyYAML 6.0.2 时，双版本导入冒烟 78/78，A/B1/B2 离线 411/411，B1 和 B2 PASS（含 B2 实际来源预检）。C 的正式数据根没有登记构建 19270912。A 的 19091860 读取侧失败另等 `read-side/result.json`。

- C 报告候选数量和已登记输入的逐包检查。无需联网即可区分未登记日志、缺少快照和损坏源文件。零候选或缺输入时给出准备命令；多候选时按已登记构建键给出可选的精确复验命令。
- `vd-fix-analyze ... prepare-inputs` 用现有观察、日志、变量清单和快照入口写入正式数据根。匿名核对构建详情和可选 Hub ID，拒绝已在工具中登记的提交请求及误提交样本；报告完整并失败才继续。日志、快照和已物化源文件按绑定与摘要复用。
- 设计方 2026-11-24 裁定：沿用现有 P4 allow-list，含 `info`、`login -s`（仅票据状态）、`files`、`fstat`、`describe`、`print`、`change -o`。票据失效时退出并给出现有待办，FatTank 自行登录。未执行真实 P4 或构建机复验。
- 两版标准和 minimal Python 套件、SHA256 及凭据预检见 `evidence-b3a23/`。

## B3a2.4 构建机 v15 跟进

设计方报告 `ee0096f` 构建机导入 80/80，B1 PASS。A 读取 19270912 并找到 16 个失败包，14 个快照成功，trustzone-tee 和 coreclr-diagnostics 快照失败。准备命令在 trustzone-tee 的 20,000 条上限处停止，C 因此缺少已登记快照。B2 有一次心跳测试失败，429/430。

| 修改 | 核对测试 |
| --- | --- |
| 默认上限改为 200,000，doctor 报告配置生效值。已有配置中显式设置的上限照常生效。P4 列表使用原命令与原 120 秒默认时限，流式写入数据根的匿名临时文件并计算 SHA256。stdout 上限 256 MiB，stderr 上限 64 KiB。按记录解析，仅保留清单需要的字段。到达行数或字节上限、协议残缺、超时均使快照失败。 | `test_large_listing_complete_or_rejected_at_exact_cap`、`test_listing_rejects_truncation_and_enforces_byte_and_time_bounds`、`test_doctor_reports_effective_listing_limit` |
| 准备命令逐包登记结果，`registered`、`reused` 或 `snapshot_failed`，含失败原因。有包失败返回 5，其余包仍处理。共享前置检查失败时停止该轮。票据失效继续使用现有人工登录待办。 | `test_continues_after_snapshot_and_log_failure`、`test_settles_then_registers_normal_events_and_reuses_valid_data`、`test_expired_ticket_uses_snapshot_todo_and_stops` |
| C 逐包核对最终日志、关联快照、快照中登记的源文件。完整包进入验证，缺项包列在结果里，诊断型快照可无源文件。部分包通过验证时返回 0 和 `verdict: PARTIAL`，无可用包返回 6。 | `test_verifier_checks_complete_packages_and_lists_incomplete_packages`、`test_missing_snapshot_refuses_without_fetch`、`test_missing_registered_source_is_reported_per_package` |
| 原心跳测试在 50 ms 间隔下假定轻载时序，调度超过 150 ms 就会产生合法中断。测试用信号确保扫描处于阻塞，按实测事件时间验证分类，等待上限取测试间隔的 60 倍。另用注入时间核对三倍间隔的边界。生产规则保持三倍阈值。 | `test_heartbeat_continues_while_scan_or_terminal_callback_waits`、`test_heartbeat_threshold_is_strict` |

双版本标准和 minimal Python 测试、同核 CPU 负载下各 50 次心跳测试、假 P4 规模测量及 SHA256 见 `evidence-b3a24/`。真实 P4 的网络延迟与两个大包的快照结果待构建机复验。

## B3a2.5 管理端构建耗时兼容

构建机 v16 的 B1 doctor 偶发 `bm_duration_unrecognized`。之后匿名页面读取只见可解析的耗时，触发值未从 v16 证据恢复。

增加天数及省略秒的紧凑格式。列表中的空值、占位符和无法解析的行给出空耗时。无法解析的行保留构建号和有界脱敏形状。时区样本跳过不可用行，doctor 汇报跳过数量和形状，无样本按既有“页面时区未验证”返回 3。已结束构建详情仍拒绝空值或异常格式，错误带位置与形状。

回归：`test_durations_with_days_or_without_seconds`、`test_duration_listing_continues_and_skips_only_unusable_running_samples`、`test_watched_running_summary_can_be_empty_ended_summary_stays_strict`、`test_doctor_reports_shapes_when_all_duration_samples_are_skipped`。

## B3a2.6 工具提交轮次恢复与分析输入

- 工具提交绑定对 x86_64 优先用非空的 x86 覆写，其余沿用主清单。只有当前架构显式登记的缺失非 shelve 行可作为系统加包，并单独记录到 `implicit_rows`。已列在输入中的包继续严格核对路径和 CL，重复与 shelve 差异仍拒绝。
- 待办包含差异类别、可确定的包键和架构，缺失及多余集合各限 20。旧停止状态保持到一次新观察证明绑定恢复，报告摘要不变也能继续。停止时 status 显示当前监控待办。
- 工具提交只使用 workflow 已登记的最终日志。准备命令按当前绑定、构建键、报告摘要、终态依据及日志文件和 sidecar 完整性验证回执，沿用原有清单与只读 P4 快照路径。C 共用这套日志校验和既有快照登记，新状态不另存一份日志。工具提交缺日志时回报 workflow loop。
- 实提交的 `submit_reason` 在点击意图和结果登记中保留，原请求 `reason` 与摘要不变。submit watch 保留两个字段，workflow status 分别显示请求和实提交理由。
- `test_batch3a26` 覆盖三个系统加包、错误架构、CL 和 shelve 拒绝、x86 覆写、配置与差异诊断，以及原轮次停机、恢复、日志复用、快照、正式任务生成和 C 验证。实提交原因回归见 `test_real_outcome_preserves_reused_request_reason_and_digest`。

## B3a2.7 分包报阻塞与人工遮盖

- 命中凭据规则时按包记录阻塞，绑定日志、快照及规则摘要。回执、待办和状态包含输入名、SHA256、适用的 depot 文件及命中模式索引。每种模式最多显示 20 个行号，确认摘要仍覆盖完整行范围。日志和源文件先筛查，之后才交给分析器。同一 tick 跳过阻塞包并继续首个可准备的包。
- 人工命令先在终端显示待处理输入与摘要前缀。带正确前缀时追加遮盖决定。新日志或快照使旧决定失效。只在内存或临时任务副本替换命中行，原登记工件保持原样。多行匹配逐行替换，已知密钥区块的内容连同首尾一起遮盖。可信模板、身份字段和完整性清单不允许通过本命令改写。
- 任务内的 LogAnalyzer、诊断、证据切片均基于遮盖后的日志。TASK.md 标明遮盖，diagnosis.json 记录详细位置。段偏移、段 SHA256、任务输入文件及任务摘要从实际副本重新计算。原登记摘要仍用于验证当前性。遮盖过的源码不可作为补丁编辑目标。
- 循环发现仍有可组包项时用普通间隔。没有可组包项时恢复原停止间隔。环回夹具覆盖阻塞隔离、新输入重试、拒绝错误前缀、行数和证据校验、源码多行范围、TTY 约束及循环间隔。


## B3a2.8 共享分析工作区

| 范围 | 实现与证据 |
| --- | --- |
| 工作区模式 | `analyzer.workspace_mode` 默认 `isolated`。共享模式允许其他 skill 和顶层目录。两种模式都校验已登记的分析 skill 摘要、封存权限和任务输入。共享接收只允许 `outputs/result.json`，其他输出使接收失败；移走后可重试同一 attempt。 |
| 清单与复核 | 准备和接收阶段按目录记录 skill 名、普通文件数、基于路径类型大小及修改时间的清单 SHA256，以及其他顶层条目的名称和类型。遍历只使用元数据。接收清单及可选敏感名称匹配标记进入 `analysis_received`，比较表和 status 展示共享摘要与标记。 |
| 可恢复阻塞 | 额外 skill、外围目录暂不可用或路径不安全时记录可恢复拒收。较早因额外 skill 写入的失效记录同样可恢复。保留既有 pending 和 attempt，tick 继续显示 `workspace_blocked`。已登记的分析 skill 或输入完整性损坏时继续永久拒收。 |
| 告警名 | 对照构建日志中的诊断和已登记诊断位置，归一化比较 `-W`、`-Wno-`、`-Werror=` 和 `-Wno-error=` 的告警名。检查选项方案及 spec 编辑的新文本。未登记的告警名报 `analysis_option_flag_unknown`。 |
| 待办 | 待办视图由事件重新生成。同一请求经后续日常观察核对一致后隐藏旧绑定差异。每轮保留最新分析待办计数。P4 源文件清单达到上限时说明快照失败和生成任务所需的条件。 |
| 溯源与离线验证 | 比较表展示结果声明的分析者版本及模型，包含 `unknown`。`validate-result` 使用与接收共享的输入及结果校验，再检查拟议编辑；不会登记接收结果或生成候选补丁。 |

回归测试位于 `vd-cosmos-core/tests/test_batch3a28.py`。覆盖共享模式清单及敏感标记、外围失败恢复、已登记输入与 skill 完整性、pending 投影、告警名与 spec 编辑、旧待办投影。分析 skill 文件字节保留，以便现存 attempt 使用原摘要。构建机命令见手册第 3、4 节。构建机原轮次和团队 hooks 的实测由 FatTank 执行。


## B3a2.9 首批分析接收反馈

| 项 | 处置与回归 |
| --- | --- |
| 1 校验错误 | `validate-result` 和 `accept` 给出字段路径和规则。四项备选先报 `/proposals/alternatives` 与 `too_many:3`，三项内的重复类型给出具体索引和 `duplicate_type`。错误不带字段内容，具体告警名错误最多回显 80 字符。参见 `test_schema_error_paths_limits_and_duplicate_type` 和 `test_cli_validates_scratch_copy_with_useful_details_without_journaling`。 |
| 2 结果模板 | RESULT-SCHEMA.md 写明至多三个备选、全局整改的登记位置和文本约束。现有轮次继续使用首个登记任务的模板摘要及副本。新的模板只用于此前没有已准备任务的轮次。参见 `test_schema_template_is_pinned_by_task_copy`。 |
| 3 溯源 | 拒绝模板占位符，允许 `unknown`。已接收的历史结果保持原样。参见 `test_provenance_placeholders_refused_and_unknown_valid`。 |
| 4 上下文源文件 | 新快照优先登记主错误，再登记同包可直接定位的宏展开和实例化说明位置。仍用原有数量、大小和版本约束。只有上下文源行核对一致且来源可编辑时才允许修改。参见 `test_local_macro_and_instantiation_notes_are_registered_with_line_checks`。 |
| 5 顶层阶段 | 分析 tick 的单包失败保留已拉取阶段。status 对当前有效的任务保留已拉取阶段，即使发布后解析指纹与原观察不同。tick 仍安排重新观察，并继续使用报告与最终日志的完整性条件。参见 `test_tick_projects_tasks_and_accepted_results_and_updates_inbox`。 |
| 6 补丁路径 | 按快照登记的包根交给原格式化工具，输出包根相对路径及 `patch-paths.json` 映射。旧快照没有包根字段时用报告登记的包根。若旧跨分支快照的文件不在该根下，拒绝生成补丁，待重新取得带包根的快照。参见 `test_repair_formats_checked_candidate_without_modifying_snapshot` 的 `git apply --check` 与 `test_patch_mapping_uses_recorded_cross_branch_root_and_refuses_foreign_depot`。 |
| 7 比较表 | 表头与数据列按同一显式列序输出，短类别使用“未分类”，完整根因写在表后。转义表格语法和 HTML。参见 `test_comparison_keeps_column_alignment_and_full_escaped_root_cause`。 |
| 8 告警名补充 | 忽略不指定具体告警的开关、空前缀和已知告警组名。具体告警仍须与诊断证据匹配。现有 spec 修改规则继续独立生效。参见 `test_generic_warning_prose_and_named_flags`。 |

本批保留封存的 SKILL.md 原字节与既有任务输入。旧快照及任务不会因为部署自动补入上下文文件。比较表在下一次接收正式结果时重建。可在临时目录复制结果并用 `validate-result --result-file` 查看校验详情，步骤见 FatTank 手册。
