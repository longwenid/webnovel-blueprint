# 本地组装与复用

## 环境与目录

仅需 Python 3.9+ 标准库，离线不调模型。设 `$S` 为本 Skill 绝对路径（非预置环境变量，执行前先解析），`$P` 为本书策划目录（路径见 `SKILL.md`）。写好源稿再运行。

```text
策划/
  质检.md
  全书.md
  进度.md                # 保存时机见 SKILL.md 的续跑协议
  V001/
    细纲.md
    写法.md
    写作包/第0001章.md
  V002/…
```

`进度.md` 模板（≤10 行）：

```text
复核：第15章税票归属已核，改动后第16章周嫂知情范围待复测
关键状态：阿宁在城南税棚，持税票与现银三吊，左腕扭伤忌发力；周嫂停业待调
待兑事项：第20章揭代缴人身份；第30章兑现船册线索
未决选项：V002 卷末是否公开船册（待作者确认）
需读位置：全书.md、V001/细纲.md、V001/写法.md 第15章
```

## 格式指针与运行契约

- **源稿红线**：源稿结构与两级 `@` 语法以 [规划与写作包](plan.md#格式红线) 为单一事实源；卷目录 `V` 加三位卷号，包中禁引未带入文档。
- **渲染**：仅用全书与本卷源稿，后卷不影响旧包。`[自检]` 和 `[自检-*]` 从 `## 本章适用` 移至文末 `## 成文自检`，无则省略。脚本不识同义标签，不推断知情。模型验卷、验包时核对故事和状态连续性。
- **聚合报错**：硬前置错（非法参数、缺 `全书.md`、编码错、首行非 `# 书名`、无卷表）立即中断；其余卷表、`@` 与章节错聚合输出前 20 条（返 `2`）。单轮批量局修，禁整文件覆写。
- **原子写盘与保护**：内容一致不重写，经同目录临时文件原子替换。包顶 SHA-256 校验保护人工改动；人工冲突使整批 `build` 写入 0。仅有计划外文件时仍更新正常包并返回 1，不动计划外文件。两类问题各列前 10 项至 stderr。原子性仅限单文件，I/O 中断时先跑 `status` 核对已写部分再续建。须同步改动回源稿、移存旧包再重建；缩卷改号后移出废弃旧包，勿直删作者文件。

## CLI 子命令与流水线

```sh
python3 "$S/scripts/assemble.py" "$P" status --snapshot
python3 "$S/scripts/assemble.py" "$P" context --chapters 1 5
python3 "$S/scripts/assemble.py" "$P" pack --chapters 1 5
python3 "$S/scripts/assemble.py" "$P" split --volume 1 --size 10
python3 "$S/scripts/assemble.py" "$P" seams --volume 1 --size 10
python3 "$S/scripts/assemble.py" "$P" build --volume 1 --next 5
python3 "$S/scripts/assemble.py" "$P" build --volume 1 --allow-partial --next 5
python3 "$S/scripts/assemble.py" "$P" check --volume 1
python3 "$S/scripts/assemble.py" "$P" audit --volume 1
python3 "$S/scripts/assemble.py" "$P" checklist --stage coarse --platform fanqie --genre 系统,玄幻
python3 "$S/scripts/assemble.py" "$P" metrics --with-skill
```

子命令参数契约（可用 `assemble.py . <action> --help` 查看）：

- **`status`**：`[--volume N] [--allow-partial] [--warn-chars N] [--encoding ENC] [--snapshot]` — 只读探针，报各卷缺口、冲突与多余文件；加 `--snapshot` 附加输出 0-Token 自动推导的续跑状态快照（免手抄进度）。
- **`context`**：`--chapters FIRST LAST [--encoding ENC]` — 同卷取材（单章可同号），折叠连续 `@` 章号；卷中带上一章细纲结果/追读与已有写法入场/情绪/信息，卷首摘入卷条件（无 `###` 分节且 `>400` 字时 stderr 提示分节，不截断）及上卷末章交接。
- **`pack`**：`--chapters FIRST LAST [--encoding ENC]` — 纯内存按需渲染单章或同卷多章独立写作包至 stdout（零磁盘写入，不扫写作包目录），适合下游写作 Agent 直取。
- **`build`**：`[--volume N] [--allow-partial] [--warn-chars N] [--next N] [--encoding ENC]` — 常规须整卷细纲齐备；无冲突落盘后自动维护根目录 `.blueprint-cache.json` 增量索引以跳过未变更卷读盘；加 `--next N`（`N > 0`）无冲突落盘后顺带输出下批最多 `N` 章 `context` 并略去齐备卷。
- **`check`**：`[--volume N] [--allow-partial] [--warn-chars N] [--encoding ENC]` — 验全量同步；加 `--allow-partial` 允许未齐整卷细纲时验已有写法全同步且无冲突/多余文件（无写法仍返非零防假绿）。全书交付前去 `--volume` 与 `--allow-partial`。
- **`metrics`**：`[--volume N] [--allow-partial] [--warn-chars N] [--with-skill] [--encoding ENC]` — 只读客观离线计量（见下节）。
- **`audit`**：`[--volume N] [--allow-partial]` — 0-Token 确定性静态硬账审计，全量检出声纹串期回退、卷级覆写到期回流、未出场挂声纹、持久化状态断档、角色命名碰撞、极端稀疏章与相邻章复读；无 P0/WARN 返 `0`，有则返回 `1`。
- **`checklist`**：`[--stage brain|coarse|full] [--platform fanqie|qidian|both] [--genre GENRES]` — 免建项目即可运行，按成熟度、平台与题材动态切片输出精简检查单，砍掉无关规则 Token 噪音。
- **`split`**：`--volume N [--size K] [--allow-partial] [--out-dir DIR]` — 将整卷待写章一次性切分为无状态自包含批次（默认每批 10 章），支持并发生成写法以消除串行乒乓。
- **`seams`**：`--volume N [--size K] [--allow-partial]` — 仅提取批间交界上下章的切口、情绪与入场信息，供单次 LLM 调用完成整卷接缝校验。
- **退出码与 `--warn-chars`**：`0` = 正常/同步（`status`/`metrics` 与成功 `context` 恒返 `0`）；`1` = `build`/`check` 遇冲突或多余文件，或 `check` 未达到所选验收范围（`build` 可成功组装已有写法）；`2` = 参数、格式、编码或 IO 错。`--warn-chars` 默认 **`0`**（不限写作包字符；仅显式传入 `> 0` 时启用超长提醒，`< 0` 返 `2`）。

## 离线计量（metrics）

- **范围**：默认离线估算组装源稿、成品和复用放大倍数。`--with-skill` 另计各提示文档及合计。公共事实分列文风、声纹与其余设定。后者占正文 >45% 且 >450 字时列触发章及其中占用最多的三个标签，仅提示复查。
- **口径**：`--encoding o200k_base` 用 tiktoken 精确计数，首次可能联网。完整交付须用相同编码另计质检、进度等文件。实际消耗按请求分列开发和创作的调用次数、输入（含缓存命中）、未缓存输入与输出。总量为输入加输出，缺日志标未知。单次试跑限定起止和请求范围，重试照计，缓存不重复加。无法拆分本轮时只报可核实范围，不用文件计数代替调用消耗。
