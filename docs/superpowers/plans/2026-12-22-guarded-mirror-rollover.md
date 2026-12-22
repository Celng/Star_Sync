# 镜像删除保护换代 Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** 删除保护触发时原地接管镜像名称并归档旧镜像。

**Architecture:** Git 层生成和验证快照；GitHub 元数据持久化换代身份以便重跑；同步引擎更新活动索引。

**Tech Stack:** Python 3.12、标准库、Git、GitHub REST 与 Actions。

**Spec:** [换代设计](../specs/2026-12-22-guarded-mirror-rollover-design.md)

## Global Constraints

- 不接管非受管仓库，不在源不可用时创建仓库，不删除旧仓库，不扩大原镜像的可见性。
- 活动库保持 `MIRROR_<仓库名>`，重跑恢复同一个暂存镜像；不推送或触发线上 Action。

## Review Focus

- 归档前失败、索引丢失、名称抢占：用脚本化 GitHub 替身回归。
- 源无权限或空源：检查没有创建或归档调用。
- 只选择默认分支、标签未选中：本地 Git 验证目标额外引用仍存在。
- 真正缺失的受管引用、Wiki 参数错误：测试空目标不假成功、真实保护和参数传递。
- 同步失败但索引保存、初始失败不保存、取消：检查步骤条件及输出。

### 任务 1：Git 快照和引用范围

- [x] 在 `tests/test_guarded_rollover.py` 添加引用保护、暂存快照和 Wiki 回归测试。
- [x] 运行 `python -m unittest discover -s tests -v` 确认旧实现出现预计的失败。
- [x] 在 `star_sync/git_mirror.py` 实现 `seed(source, git_config, open_target, expected_refs=None)`，返回目标、分支和默认分支头；保护缺失的受管引用，普通推送保留未选择项；禁用临时 Git 自动维护。
- [x] 运行测试确认 Git 行为和旧调用兼容。

### 任务 2：换代与恢复

- [x] 用 GitHub 替身验证 `tests/test_guarded_rollover.py` 的验证、改名、归档顺序和失败续跑。
- [x] 在 `star_sync/rollover.py` 实现换代 ID、名称和分步恢复；更新 `models.py`、`github.py`、`naming.py` 和 `sync_engine.py`，保存活动镜像和归档记录。
- [x] 运行测试确认目标与索引切换、不可用源不变更目标。

### 任务 3：索引回写与验收

- [x] 为索引创建标记设置回归测试；更新 `sync_engine.py` 和工作流：同步步骤已保存且未取消时才回写，不吞同步错误。
- [x] 运行完整 unittest、工作流 YAML 解析和 diff 检查；不提交、不推送。
- [x] 独立复核整个工作区；补充 12 项回归并通过完整测试（65 项）。

## 实施决定

- 主分支是唯一可运行会写镜像和索引的工作流分支；防止从其他分支误把提交推到 `main`。
- 已确认换代的活动仓库仍可同步，即使旧归档之后消失；没有可靠索引且归档链缺失时拒绝采取新的写操作。
- Wiki 使用显式引用推送，避免附带删除目标默认分支。
- 普通 Git 推送复核源和目标 ID，并使用已比较的引用租约；名称校验与 Git 写入不是服务端的同一原子操作，不能把这层校验视为完全消除并发改名窗口。
- 暂存库只发布精确验证过的快照；库描述保存摘要，接管后的恢复用该摘要复验，不要求上游仍停在原来的提交。没有有效凭据或源不可读时不归档。
- 关闭删除保护时不在 Git 推送中删除当前默认分支；引擎先切换默认分支，下一轮再清理仍属于配置范围的旧引用。
