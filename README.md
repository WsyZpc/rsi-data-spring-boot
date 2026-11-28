# RSI 后端项目

基于 [上游 Spring Boot 项目](https://github.com/ymxiong/rsi-flow-spring-boot) 的 `254574c`，包含 PLE 审查流程、原子能力注册、局部补证与修订、交付和断点恢复。编排引擎仍使用项目 POM 中的 `flow-spring-boot-starter 0.4.14`。

## 第二周验收进度

截至 2026-11-28，六道 PLE 开发题拆出的 10 条案例中，**7 条通过、2 条部分完成、1 条尚未通过**。

- **通过**。P01–P05、P08、P10。LES 的 P01–P03 均通过，整题本地复评为 51/82。填土 P04、P05 以固定回复回放验收，通用自动清单版待实跑。
- **部分完成**。工程估算 P06 的 2.36 数量已通过，小计和保函额待补。P07 已写明坡道无匹配项，仍待补 C-6 平面图出处。
- **尚未通过**。E119 的 P09 已通过固定回复回放，新版实际模型产物待复评。

[逐条验收与评分证据](https://github.com/WsyZpc/ple-research/blob/main/results/evidence/week02/README.md)

## 在 WSL 解压六题任务材料

PLE 的原始题库通过官方授权取得。以下以本地的 `data.zip` 为例，假设压缩包内是 `data/tasks/<任务 ID>/` 的结构。请在 WSL 内解压到 Linux 主目录 `~/ple-week02`。这样可以保留原目录和 Windows 文件系统不支持的文件名。 [PLE 数据集访问条款](https://huggingface.co/datasets/google/physical-engineerings-last-exam/blob/main/README.md?code=true)

# 附件里面有data数据集

打开 Ubuntu（WSL）终端，运行下面的命令。把 `你的Windows用户名` 和 `data.zip` 换成自己的用户名及文件名。如果文件在桌面，把 `Downloads` 改为 `Desktop`。

```bash
archive='/mnt/c/Users/你的Windows用户名/Downloads/data.zip'
dest="$HOME/ple-week02"
tasks="$dest/data/tasks"

if python3 -m zipfile -e "$archive" "$dest" &&
   test -r "$tasks/les-mesh-resolution/instruction.md" &&
   test -r "$tasks/les-mesh-resolution/task.toml"; then
  printf '已解压，LES 题面和任务配置可读取：%s\n' "$tasks"
else
  printf '请检查 ZIP 路径和解压后的目录层级。\n' >&2
fi
```

**题库路径填各题目录的共同父目录。** 如果压缩包多包了一层目录，用 `find "$dest" -name task.toml` 查看实际位置。例如找到 `…/tasks/les-mesh-resolution/task.toml`，就把 `…/tasks` 填入下面的设置。保留每题的 `environment/` 和评分需要的 `tests/`。

**WSL 前端和评分器**在各自的启动终端设置 `PLE_TASKS_ROOT`。如果压缩包的目录层级不同，把下面的路径换成实际路径。

```bash
export PLE_TASKS_ROOT="$HOME/ple-week02/data/tasks"
```

**Windows IDEA 后端**在运行配置的环境变量中设置 `PLE_TASK_ROOT`。在刚执行过 `export` 的 WSL 终端运行 `wslpath -w "$PLE_TASKS_ROOT"`，把输出的完整路径复制到该变量中，然后重启后端使配置生效。默认 Ubuntu 的路径形如 `\\wsl.localhost\Ubuntu\home\你的WSL用户名\ple-week02\data\tasks`。

组员也可用各自获批的 Hugging Face 账号，在研究仓执行六题下载脚本。使用本 README 下方安装的评分工具时，将 `PLE_KIT` 指向 `~/ple-eval-kit`。脚本默认将题库放在 `~/ple_harness/data/tasks`。 [官方题库下载与复跑步骤](https://github.com/WsyZpc/ple-research/blob/main/experiments/rsi/REPRODUCE.md)

## Windows 首次启动

先从课程渠道取得 PLE 开发集和 Maven 依赖仓的访问配置。两份 README 的示例统一使用后端 `18080`、前端 `3000`。Docker 可留到需要自动评分时再配置。

```powershell
git clone https://github.com/WsyZpc/rsi-data-spring-boot.git
cd rsi-data-spring-boot
```

### 安装依赖

1. 在 IDEA 中打开仓库根目录的 `pom.xml`，将项目 SDK 和 Maven 导入使用的 JDK 都设为 **Java 8**，然后重新加载 Maven 项目。若课程依赖解析失败，先检查课程 Maven 配置是否生效。
2. 建议用 Python 3.11。下例新建独立环境，也可使用现有 Conda 环境。`python.exe` 必须和下面 IDEA 的 VM options 指定的是同一个解释器。下例包含第六题生成和回读 IFC 所需的库。

```powershell
py -3.11 -m venv "$env:USERPROFILE\rsi-review-venv"
$python = "$env:USERPROFILE\rsi-review-venv\Scripts\python.exe"
& $python -m pip install pypdf python-docx openpyxl ifcopenshell shapely
& $python -c "import sys, pypdf, docx, openpyxl, ifcopenshell, shapely; print(sys.executable)"
```

题库路径指向包含各题目录的 `data/tasks`。例如 `C:\ple\data\tasks\les-mesh-resolution\instruction.md` 存在时，`PLE_TASK_ROOT` 填 `C:\ple\data\tasks`。保留题库原来的 `environment/files` 或 `environment/filesystem` 目录结构。

### 在 IDEA 运行 `AppTestStarter`

打开「运行 → 编辑配置」，新建 **Application**，按下表填写。

| 配置项 | 值 |
| --- | --- |
| JRE | Java 8 |
| Use classpath of module | `core-test` |
| Main class | `com.horsecoder.common.whuTalent.core.test.starter.AppTestStarter` |
| Working directory | 仓库根目录 |
| Program arguments | `--server.port=18080` |

通过「修改选项 → 添加 VM 选项」填入下面一行，将 Python 路径替换成上一节打印的完整路径。

```text
-Dsun.net.spi.nameservice.provider.1=dns,local-dns-provider -Dsun.net.spi.nameservice.provider.2=default -Dple.python="C:\path\to\python.exe"
```

在同一配置的 Environment variables 中添加：

| 变量 | 用途 |
| --- | --- |
| `PLE_TASK_ROOT` | 本机 PLE 开发集的 `data/tasks` 绝对路径 |
| `PLE_LLM_BASE_URL` | 运行需要模型的题目时，填 OpenAI 兼容接口的基础地址，例如 `https://你的模型网关/v1` |
| `PLE_LLM_API_KEY` | 运行需要模型的题目时，填自己的 Key，只保存在本机运行配置 |
| `PLE_LLM_MODEL` | 填该接口可用的模型名。省略时使用 `qwen3.5-plus` |

点击运行，等控制台出现 `Tomcat started on port(s): 18080`，再打开 [本机 API 文档](http://127.0.0.1:18080/v2/api-docs)。`AppTestStarter` 会启动本地嵌入式数据库，数据库端口为 `49910`。若日志提示端口占用或数据库连接失败，先检查是否还有另一份后端实例在运行。如果改用其他 HTTP 端口，前端的 `RSI_BACKEND_ORIGIN` 和终端脚本的 `-Uri` 也要改到同一端口。

如果 API 文档能打开，但运行返回 `HTTP 700` 且 IDEA 日志提示「流程未找到」，先确认当前启动的是本仓库里的 `AppTestStarter`。重新加载 Maven、执行「构建 → 重新构建项目」并重启后端，让本仓库的流程 JSON 和 Python 资源进入运行类路径。

### 跑一题验证交付

按[前端启动指南](https://github.com/WsyZpc/rsi-data-platform/blob/main/README.md#首次运行)启动页面后，先用「LES 网格分辨率」联调。使用本仓库默认配置时，后端按题库原始证据生成 Word，适合在还未配置模型 Key 和 Docker 时验证链路。点击「运行」后，查看回读状态、交付物路径和追踪编号。

第六题可从前端选择「数据中心 IFC」后点击「运行」。后端用 `FLOW_PLE_SITE_REVIEW` 从原始模板和人工布置生成新 `model.ifc`，再做回读与门禁判定。工程约束和可行性由可选的原评分器评估。

也可以从后端仓库根目录直接用 PowerShell 跑默认的 LES 流程。将示例路径替换成自己的题库路径。

```powershell
$board = & '.\scripts\run_les_review.ps1' -TaskId 'les-mesh-resolution' -TaskRoot '\\wsl.localhost\Ubuntu\home\你的WSL用户名\ple-week02\data\tasks'
$board | Format-List route_status, retry_count, schema_ok, artifact_path, trace_id
```

交付物默认保存在当前 Windows 用户目录下的 `ple-submissions`。回读状态看 `schema_ok`，工程验收按 `route_status` 和实际交付内容核对。通信暂停时，可用 `scripts/replay_review.py` 读取该次 `final.json` 并传入 `resume`。

## 不使用 Docker 的证据查验

**可以跳过 Docker 配置，直接运行 RSI 并人工查验本次交付物。** Docker 仅用于下方的 PLE 自动评分。

1. 运行所选题目，用返回的 `artifact_path` 打开本次生成的 Word 或 IFC，并记录 `trace_id`，以便回查同一次运行的结果。
2. 打开[研究仓的周任务修复对照 CSV](https://github.com/WsyZpc/ple-research/blob/main/results/evidence/week02/%E5%91%A8%E4%BB%BB%E5%8A%A1_10%E6%9D%A1%E4%BF%AE%E5%A4%8D%E5%AF%B9%E7%85%A7.csv)。按「任务 ID」找到对应的 P01–P10 条目，先核对「同一输入及关键材料」，再逐条按「通过判据」查验交付物中的数值、依据和处置结论。
3. 参考「修复前实际结果」写下本次对照结论，标记通过、部分完成或尚未通过，并记录产物路径和关键证据位置。若本轮没有交付物，记录运行状态和诊断。

使用这条路径时，查验记录可作为周任务的验收证据，本次 PLE 分数标记为「未自动评分」。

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

需要模型裁判的题目还需设置本机的 `JUDGE_BASE_URL`、`JUDGE_MODEL`、`JUDGE_API_KEY`。切回后端仓库根目录，使用评分工具的 Python 环境执行脚本。下面以景观题为例，路径换成当前机器的实际路径。

```bash
export PLE_TASKS_ROOT="$HOME/ple-week02/data/tasks"
export PLE_SCORE_ARTIFACT_ROOT='/mnt/c/Users/你的用户名/ple-submissions'
export ARTIFACT_PATH='/本次交付物的实际路径/Memo_to_Callaway_L4_Revision.docx'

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

- [前端仓库](https://github.com/WsyZpc/rsi-data-platform)
- [研究报告与案例证据](https://github.com/WsyZpc/ple-research)
