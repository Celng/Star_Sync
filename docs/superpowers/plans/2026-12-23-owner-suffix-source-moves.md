# 同名后缀与源路径迁移实施计划

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:executing-plans or superpowers:subagent-driven-development to implement the tasks in order.

**目标：** 按所有者为整个同名组分流，并在源仓库 ID 不变但名称或所有者变化时保留旧镜像并接管新的命名槽位。

**架构：** 命名层先确定稳定名称和占用关系；引擎同时保存当前观测源和已绑定源；换代层按不可变 ID、原路径和快照凭据恢复远端未完成的操作。

**技术栈：** Python 3.12、Python 标准库、Git、GitHub REST、GitHub Actions。

**设计：** [同名镜像命名与源仓库变更换代](../specs/2026-12-23-owner-suffix-source-moves-design.md)

## 全局约束

- 活动同名镜像统一 `MIRROR_<name>_<owner>`，对应归档保留归档 ID，并把原所有者放在末尾，如 `MIRROR_<name>__archive_<id>_<owner>`。不使用 `by` 或字面方括号；不超过 100 字符。
- 同名改名保留仓库 ID、历史和平台对象；源同 ID 路径变更创建新验证镜像，旧的归档，不删除历史。源不可用或身份不明时不建库。
- 不覆盖第三方或索引绑定到其他源 ID 的仓库，不从开发环境执行实际镜像迁移。按后续授权推送至 `main`，由用户自行测试，不派发 Action。

## 复核重点

1. Star 顺序反转、仅剩一个同名源以及长名称截断时，已分配名称仍稳定。
2. 旧归档已解档或已改名但未重新归档，不能被发现逻辑误选为活动镜像。
3. 转移源所有者但短名不变时，目标仍可能是旧镜像的当前名称；只有验证完暂存快照才允许腾出目标名。
4. 索引滞后与同名路径被不同 ID 重用，不允许把历史迁给新源。
5. 同名组加入新源与原有镜像的一次换代可能同轮发生；两种流程依次处理、不能重复建暂存库。

### 任务 1：全局命名与绑定状态

**文件：** `star_sync/naming.py`、`star_sync/models.py`、`tests/test_guarded_rollover.py`。

- [ ] RED：测试三个不同所有者的 `skills` 按 Star 顺序正反两次均生成各自的后缀名；索引中的后缀绑定在冲突消失后保留；源 ID 不同但完整名相同不会得到旧库绑定；长名称截断不丢失作者或归档 ID。
- [x] 实现命名计划：全局计算名称并保留已有 `owner_suffix`，需要让位时先处理已有活动绑定。不可迁移源只占实际名称。`source_full_name` 在交接成功后才更新；归档旧源路径单独按不可变 ID 保存，旧索引仍可读取。所有名称比较不区分大小写。
- [x] 运行命名回归：测试位于 `tests/test_guarded_rollover.py` 的 `OwnerNamingTests`。

### 任务 2：同名组活动镜像和历史归档改名

**文件：** `star_sync/github.py`、`star_sync/naming.py`、`star_sync/sync_engine.py`、`star_sync/rollover.py`、`tests/test_guarded_rollover.py`。

- [ ] RED：模拟原 `MIRROR_skills` 改名并保留 ID/Issue 映射；目标被占用时完全不写；归档迁移顺序为解档、改名、重新归档；分别模拟解档请求结果不明、改名失败、重新归档失败和索引未保存，重跑识别原 ID 并恢复。归档无 Git push。
- [ ] 实现活动镜像原地改名和归档改名；归档的 ID、已验证源归属、预期旧名/新名必须可从持久化记录或可核对的现有归档链确定，不能靠内存标志。新旧名称对应同一 ID 才恢复；旧库暂时解档时不进入普通同步或换代候选。按 ID 更新保存的历史路径，而非重复插入记录。
- [ ] GREEN：运行本文件的集成级测试，检查两轮调用顺序、仓库 ID 和索引状态，而非只检查 API 方法调用计数。

### 任务 3：源改名与转移后的镜像换代

**文件：** `star_sync/sync_engine.py`、`star_sync/rollover.py`、`star_sync/naming.py`、`tests/test_guarded_rollover.py`。

- [ ] RED：测试 `alice/project` → `alice/toolkit`（不同短名）、`alice/project` → `team/project`（同短名）、新名遇到同名组、源不可读、原路径被不同 ID 重用、上线后归档前失败、两轮间索引滞后。旧库无内容写入，新索引绑定新仓库 ID 与新源路径，历史保留旧路径及旧所有者。
- [ ] 改造换代入口，明确区分当前源身份、已绑定旧源路径、旧镜像名称及目标活动名。源改名/转移时先验证新源快照；暂存凭据兼容旧格式并绑定不可变源 ID、前代 ID 与预期目标名。仅在验证成功后移走旧库、接管新名、重新校验并归档。先完成同一源的已开始操作，不覆盖前代快照凭据，不递归创建多代。
- [ ] GREEN：运行新增及原换代套件；确认源路径只在成功接管后提交绑定（观测路径可先变化）。

### 任务 4：验收

- [x] 在 Python 3.12.16 全量运行 `python -m unittest discover -s tests -q`，101 项通过；`git diff --check` 和工作流条件均通过。未运行新的线上同步。
- [x] 独立复核发现并修复暂存后的所有者转移、连续转移时的中间代恢复，以及深度 1 下未变化分支影响删除比例；均先复现失败再通过。保留暂时无法迁移的 PR 编号也有回归。解档/改名/重新归档目前只通过 GitHub 替身验证。

本地回归已覆盖真实报错中的两个同名组、同名活动 ID 保留、让位顺序、不可用源仅占实际名称、过期索引修复、两代归档分离、归档中断后源不可读、活动 HEAD 推进和依次完成旧接管与新源换代。
