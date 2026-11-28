# RSI 后端项目

基于 [上游 Spring Boot 项目](https://github.com/ymxiong/rsi-flow-spring-boot) 的 `254574c`，包含 PLE 审查流程、原子能力注册、局部补证与修订、交付和断点恢复。编排引擎仍使用项目 POM 中的 `flow-spring-boot-starter 0.4.14`。

## 第二周验收进度

截至 2026-11-28，六道 PLE 开发题拆出的 10 条案例中，**7 条通过、2 条部分完成、1 条尚未通过**。

- **通过**。P01–P05、P08、P10。LES 的 P01–P03 均通过，整题本地复评为 51/82。填土 P04、P05 以固定回复回放验收，通用自动清单版待实跑。
- **部分完成**。工程估算 P06 的 2.36 数量已通过，小计和保函额待补。P07 已写明坡道无匹配项，仍待补 C-6 平面图出处。
- **尚未通过**。E119 的 P09 已通过固定回复回放，新版实际模型产物待复评。

[逐条验收与评分证据](https://github.com/WsyZpc/ple-research/blob/main/results/evidence/week02/README.md)

## 六题题库与本地 data.zip

PLE 的原始题库通过官方授权取得。已有本地 `data.zip` 时，压缩包内含六个 `data/tasks/<任务 ID>/` 目录。每题包括 `instruction.md`、`task.toml`、`environment/` 和 `tests/`。部分文件名含 Windows 文件系统不支持的字符，请在 WSL 中解压到 Linux 目录。 [PLE 数据集访问条款](https://huggingface.co/datasets/google/physical-engineerings-last-exam/blob/main/README.md?code=true)

例如，桌面上的 `data.zip` 可在 WSL 中这样解压。把路径里的用户名替换成实际的 Windows 用户名。

```bash
archive='/mnt/c/Users/你的Windows用户名/Desktop/data.zip'
python3 -m zipfile -e "$archive" "$HOME/ple-week02"
test -f "$HOME/ple-week02/data/tasks/les-mesh-resolution/task.toml"
```

Windows IDEA 的 `PLE_TASK_ROOT` 填解压后包含六个任务子目录的 `tasks` 层。在默认 Ubuntu 发行版中，路径形如：

```text
\\wsl.localhost\Ubuntu\home\你的WSL用户名\ple-week02\data\tasks
```

前端和评分器在 WSL 运行时，可在各自的启动终端设置这个变量。

```bash
export PLE_TASKS_ROOT="$HOME/ple-week02/data/tasks"
```

组员也可用各自获批的 Hugging Face 账号，在研究仓执行六题下载脚本。使用本 README 下方安装的评分工具时，将 `PLE_KIT` 指向 `~/ple-eval-kit`。脚本默认将题库放在 `~/ple_harness/data/tasks`。 [官方题库下载与复跑步骤](https://github.com/WsyZpc/ple-research/blob/main/experiments/rsi/REPRODUCE.md)

## 环境和启动

1. 在 IDEA 中以 Maven 项目打开 `pom.xml`，使用 Java 8。课程依赖从课程 Maven 仓库解析，按课程说明配置 Maven 的仓库访问。
2. 安装 Python 3.9 或以上，并用同一个解释器安装 `pypdf`、`python-docx`、`openpyxl`。跑 IFC 模型检查时再安装 `ifcopenshell`。
3. 在 IDEA 新建 Application 运行配置，模块用 `core-test`，主类用 `com.horsecoder.common.whuTalent.core.test.starter.AppTestStarter`，Program arguments 填 `--server.port=18080`。
4. VM options 填下列参数，并把 Python 路径改成自己的。

```text
-Dsun.net.spi.nameservice.provider.1=dns,local-dns-provider -Dsun.net.spi.nameservice.provider.2=default -Dple.python="C:\path\to\python.exe"
```

在同一配置的 Environment variables 中添加：

| 变量 | 用途 |
| --- | --- |
| `PLE_TASK_ROOT` | 本机 PLE 开发集的 `data/tasks` 绝对路径 |
| `PLE_LLM_BASE_URL` | 自己使用的兼容模型接口地址 |
| `PLE_LLM_API_KEY` | 自己的模型 Key，只填在本机运行配置 |
| `PLE_LLM_MODEL` | 可选，默认 `qwen3.5-plus` |
| `RSI_DB_PASSWORD` | 使用需认证的数据库配置时填写 |

启动后打开 [本机 API 文档](http://127.0.0.1:18080/v2/api-docs) 确认服务响应。从项目根目录执行下面的命令可单跑 LES，实际题库由课程渠道提供。

```powershell
$board = & '.\scripts\run_les_review.ps1' -TaskId 'les-mesh-resolution' -TaskRoot '\\wsl.localhost\Ubuntu\home\你的WSL用户名\ple-week02\data\tasks'
$board | Format-List route_status, retry_count, schema_ok, artifact_path, trace_id
```

前端也可发起同一流程。Word 回读通过表示产物可以读取，工程验收状态看 `route_status`。通信暂停时，可用 `scripts/replay_review.py` 读取该次 `final.json` 并传入 `resume`。

## 对本次交付物评分

六题共用 [PLE 评分工具](https://github.com/google-research/ple/tree/8320f0402fdca9f42476607f72bcfd5271cd50c9)。每道题保留自己的 `task.toml`、验证器 `tests/` 和交付路径。评分脚本校验评测入口、开发集索引与锁文件版本，再把本次的交付物装入评分包。原题数据按上文的题库步骤准备。评分使用的 `tests/` 由评测工具读取。

在 Ubuntu 或 WSL 准备 Docker、uv 和固定版本的评分工具。

```bash
git clone https://github.com/google-research/ple.git ~/ple-eval-kit
cd ~/ple-eval-kit
git checkout 8320f0402fdca9f42476607f72bcfd5271cd50c9
uv sync --frozen
uv tool install 'harbor==0.20.0' --with websockets
docker info
```

设置本机的 `JUDGE_BASE_URL`、`JUDGE_MODEL`、`JUDGE_API_KEY`。回到后端仓根目录，使用评分工具的 Python 环境执行脚本。下面以景观题为例，路径换成当前机器的实际路径。

```bash
~/ple-eval-kit/.venv/bin/python scripts/score_ple_artifact.py \
  --kit "$HOME/ple-eval-kit" --tasks-dir "$PLE_TASKS_ROOT" \
  --task landscape-sheet-revision --artifact "$ARTIFACT_PATH" \
  --artifact-root "$PLE_SCORE_ARTIFACT_ROOT" --runs-dir "$HOME/ple-score-runs"
```

`ARTIFACT_PATH` 取自本轮后端返回的 `artifact_path`。评分脚本要求该文件在 `PLE_SCORE_ARTIFACT_ROOT/<任务 ID>/` 下。Windows 后端和 WSL 评分器配合时，支持把后端返回的 Windows 盘符路径映射到 WSL 挂载盘。比如后端默认交付父目录对应 `/mnt/c/Users/你的用户名/ple-submissions`。如后端设置了 `PLE_ARTIFACT_ROOT`，使用它在 WSL 中的对应路径。

输出为一行 JSON，`state=measured` 时返回实测分数。完整 `results.json` 和 `evaluator.log` 保存在输出目录。附加 `--prepare-only` 可只核验评分包及交付物哈希。

## 代码入口

- [编排定义](core-flow/src/main/resources/flow/Orchestration/)保存在后端项目。
- [原子能力注册](core-flow/src/main/resources/flow/Skills/)对接 Spring Flow 节点。
- [Python 能力实现](core-flow/src/main/resources/skills/)负责证据读取、复算、审查和导出。

## 其他仓库

- [前端应用](https://github.com/WsyZpc/rsi-data-platform)
- [后端应用](https://github.com/WsyZpc/rsi-data-spring-boot)
- [研究说明、案例 CSV 和复跑证据](https://github.com/WsyZpc/ple-research)
