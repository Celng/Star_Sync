# DEVELOPTMENT.md

## 当前状态

- 日期：2026-12-08
- 目标：修复 Star 镜像同步误覆盖自有导入仓库的问题，迁移镜像命名规则并完成远端仓库改名。
- 状态：代码、索引和远端仓库迁移已完成，待最终提交。

## 已确认根因

旧版 `choose_mirror()` 在索引记录的镜像仓库 ID 不存在时，会继续按 `mirror_full_name` 或名称回退查找目标。它没有验证目标仓库描述是否属于当前源仓库，因此当历史镜像被删除后，名称相同或被重新使用的自有仓库可能被识别为镜像。随后 `GitMirror.sync()` 会对该仓库执行 `push --mirror`，造成导入内容被覆盖。

旧版删除保护只比较 Git 文件删除量，无法识别源仓库已经被 GitHub 删除。`SyncEngine.run()` 也把源仓库不在当前 Star 列表中的情况统一标记为 `unstarred`。

## 实现路径

- `star_sync/naming.py`
  - 新镜像名称统一为 `MIRROR_<仓库名>`，保留 GitHub 100 字符上限。
  - 只允许描述严格匹配 `Git mirror of <owner>/<repo>` 或历史兼容描述 `Private Git mirror of <owner>/<repo>` 的仓库作为目标。
  - 目标名称被任何仓库占用时返回冲突，不再生成作者名前缀或使用其他回退名称。
  - 索引中的目标 ID 如果指向没有当前源仓库镜像描述的仓库，返回 `unmanaged` 冲突，阻止 Git 操作。

- `star_sync/github.py`
  - 增加 `get_repository()`，用于在历史源仓库不在 Star 列表时读取源仓库状态。

- `star_sync/sync_engine.py`
  - 对缺席 Star 列表的历史源仓库执行只读存在性检查。
  - GitHub 404 标记为 `source_deleted`，保留现有镜像并跳过同步。
  - 其他 API 错误标记为 `source_check_error` 并使本轮失败，避免在状态不确定时写入镜像。
  - 新建仓库统一使用稳定的 `Git mirror of <owner>/<repo>` 描述。

- `tests/test_star_sync.py`
  - 增加新命名、名称占用、未管理目标、源仓库删除零 Git 调用等回归测试。

## 远端迁移记录

- 17 个仍存在且描述与索引源仓库精确匹配的旧 `_mirror` 仓库已使用 `gh repo rename` 改为 `MIRROR_<仓库名>`。
- 仓库 ID 保持不变，内容和历史未执行删除操作。
- `NanmiCoder/MediaCrawler` 的旧镜像 ID `1485237892` 在远端返回 404，因此没有对应的当前 `_mirror` 仓库可改名。
- `Celng/MediaCrawler` ID `1487492446` 描述为空且 `fork=false`，已确认不是同步器镜像，未被改名、删除或写入。
- `.star-sync/index.json` 已同步更新 17 个 `mirror_full_name`，18 条记录的 `name_strategy` 均为 `prefix`。缺失的 MediaCrawler 历史 ID 保留在索引中作为证据，不绑定到 `Celng/MediaCrawler`。

## 验证结果

- `python -m unittest discover -s tests -v`：30 项通过。
- `python -m compileall -q sync.py star_sync tests`：通过。
- `git diff --check`：通过。
- GitHub 远端核验：17 个索引镜像的名称和 ID 与 `MIRROR_` 规则一致，名称不匹配数为 0。

## 历史调查与恢复

- 初始工作区没有 `DEVELOPTMENT.md`，本文件于 2026-12-08 建立。
- 首次索引写回使用 JSON 重序列化，造成全文件格式变化。已恢复到 `HEAD` 的原始排序和 BOM 格式，仅保留必要的 35 行索引差异。
- Git Bash 在本机执行环境中出现 `Win32 error 5` 和 `cmd.exe` 引号转发问题，后续按用户要求切换为提升权限 PowerShell 完成远端操作。
