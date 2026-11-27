# 任务跟踪

现有 [V1 规格](../spec.md) 在 `docs/spec.md`。后续开发使用 `.scratch/` 下的本地 Markdown 文件跟踪。

## 规格和任务单

- 发布规格时，写入 `.scratch/<feature>/spec.md`。
- 发布任务单时，每张单独写入 `.scratch/<feature>/issues/<NN>-<slug>.md`，从 `01` 开始编号。
- 读取任务单时，按用户提供的路径查找，或按当前功能目录中的任务编号查找。
- 用 `Blocked by: NN, NN` 记录同一功能内的前置任务。前置任务全部关闭后，当前任务即可开工。
- 用 `Status:` 记录 [分诊状态](triage-labels.md)，在文件末尾的 `## Comments` 下追加讨论。

## Wayfinder

- 将地图写入 `.scratch/<effort>/map.md`，保留笔记、已定决策和未解问题。
- 将决策任务写入同一工作目录的 `issues/<NN>-<slug>.md`，用 `Type:` 记录类型。按地图顺序选取首个未关闭、无未完成前置任务、无人领取的任务。
- 领取时写入 `Status: claimed`。解决后在 `## Answer` 中记录结论，改为 `Status: resolved`，并在地图的已定决策中添加链接。
