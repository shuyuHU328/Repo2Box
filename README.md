# Repo2Box

Repo2Box 为开发团队和编码智能体（Coding Agent）自动构建和维护项目沙箱。它从 Git 仓库中找出运行项目所需的依赖、配置和启动步骤，让团队成员能在新沙箱里重建已经调通的开发环境。

## 构建沙箱

```bash
repo2box build ./orders --rev main --goal "启动服务，验证订单读写" --out ./runs/orders
```

Repo2Box 优先使用仓库已有的配置，必要时通过 [OpenCode](https://opencode.ai/) 生成或修复 [Dev Container](https://containers.dev/) 配置。在新沙箱中独立重建并验证订单读写后，团队就可以用 `./runs/orders` 作为后续构建的基线。

## 复用与升级

```bash
# 在新分支上复用原环境，验证订单读写
repo2box build ./orders --rev feature/discounts --baseline ./runs/orders

# 固定原来的代码版本，检查升级 Node.js 对订单读写的影响
repo2box upgrade --baseline ./runs/orders --instruction "将 Node.js 从 20 升到 22"
```

`build --baseline` 检查两次提交之间的变化，优先沿用原配置。工作目录、Dockerfile 或构建上下文迁移时，启用的智能体可以重新规划环境，关闭智能体时会列出缺失的路径。

`upgrade` 对比新旧环境，核实实际生效的版本，列出升级后才失败的操作。连续升级会沿用之前验证过的组件约束。例如先升级 Node.js，再升级 Python，第二次仍会核对 Node.js。用 SDK 指定升级要求时，请沿用原组件的检查名称，明确填写新的 `expected` 才会替换同名目标。

命令行和 [Python SDK](src/repo2box/engine.py) 都支持这两种操作。每次运行都有独立的输出目录，用来保存配置、脚本和验证记录。任务结束后沙箱自动回收，原仓库保持不变。

运行结束后，终端会显示中文摘要，也可以从 `result.json` 的 `summary` 字段读取。自动化脚本可通过 `--json` 获取任务状态 `status`、可复用标记 `reusable` 和升级建议 `recommendation`。

可复用的环境会在输出目录中留下 `experience.json`，记录关键搭建步骤、版本和验证经验。升级时，Repo2Box 会把所选基线中通过校验的摘要提供给 OpenCode，升级结论以本次实测为准。

## 安装

在同一台 Linux 主机上准备 Git、Python 3.12+、[uv](https://docs.astral.sh/uv/)、Docker Engine 和 Buildx。确保当前用户能访问 Docker，Repo2Box 和 OpenSandbox Server 使用同一个 Docker Engine。

```bash
git clone https://github.com/shuyuHU328/Repo2Box.git
cd Repo2Box
uv sync --locked
source .venv/bin/activate
repo2box --help
```

### 连接 OpenSandbox Server

Repo2Box 通过 OpenSandbox Server 创建和回收沙箱。已有服务可以直接使用。首次部署请参照 [OpenSandbox 官方安装指南](https://open-sandbox.ai/getting-started/installation)和[快速入门](https://open-sandbox.ai/getting-started/)自行安装并启动 Docker 后端。

Repo2Box 默认连接 `http://127.0.0.1:27861`。如果沿用官方示例的 `8080` 端口，先执行 `export OPEN_SANDBOX_DOMAIN=127.0.0.1:8080`。使用 HTTPS 时，设置 `OPEN_SANDBOX_PROTOCOL=https`。

在仓库根目录检查服务状态。

```bash
python scripts/check_opensandbox.py
```

脚本只请求 `/health`，不验证密钥。服务启用鉴权时，构建前请设置 `OPEN_SANDBOX_API_KEY`。

### 配置模型

首次使用时，配置一个支持工具调用和流式输出的 OpenAI 兼容接口。

```bash
repo2box configure-model
```

按提示输入 Base URL、模型 ID 和 API Key。密钥以明文保存在 `~/.config/repo2box/model.json`，文件权限为 `600`。

> OpenCode 会读取源码，命令输出也可能发送给模型服务商。请只运行可信且允许发送给模型的项目。

### 在 Python SDK 中使用私有仓库

可以为每个任务单独设置模型和超时，已有的本地配置保持不变。私有仓库使用 HTTPS 克隆地址和只读访问令牌。

```python
from repo2box import Engine, GitCredentials, ModelConfig


async def build_private(url, username, token, base_url, model_id, api_key):
    git = GitCredentials(repo_url=url, username=username, token=token)
    model = ModelConfig(base_url=base_url, model=model_id, api_key=api_key)
    engine = Engine(model=model, timeout=600)
    return await engine.build(url, goal="运行单元测试", git_credentials=git)
```

Git 凭据仅用于克隆指定仓库，重定向会被拒绝。复用或升级时需要再次传入 `git_credentials`，基线中不保存令牌。

### 预构建共享依赖

首次构建时可以让 OpenCode 检查已有的 `postCreateCommand`，把可共享的安装步骤移入镜像。

```bash
repo2box build ./orders --prebuild --out ./runs/orders
```

Python SDK 使用 `Engine(prebuild=True)`。标准 Dockerfile 本身就支持预构建，无需此选项。这个选项用于额外分析尚未拆分的安装命令，可能增加一次模型交互，仅用于无基线、启用智能体的构建。

例如原来的命令为 `pip install -r requirements.txt && mkdir state`。安装步骤可以移到 Dockerfile，工作区仅执行 `mkdir state`。如果没有剩余初始化操作，生成的配置会省略 `postCreateCommand`。安装依赖需要个人输入或无法确认可共享时，保留实例内执行。

引擎将选定的依赖清单复制到镜像内的 `/opt/repo2box/deps`，在该目录执行安装。镜像构建完成后，试跑和独立重建使用同一镜像 ID。拆分决定可在 `reports/prebuild.json` 中查看，最终生效的配置以 `plan.json` 和输出目录的 `.devcontainer/` 为准。原仓库保持不变。

### 从基线创建工作区

构建沙箱随任务结束回收。需要保留开发环境时，可用 Python SDK 从已验证的基线创建独立工作区。

```python
from datetime import timedelta
from repo2box import Baseline, provision_workspace


async def create_workspace():
    return await provision_workspace(
        Baseline("./runs/orders"), lifetime=timedelta(hours=1), timeout=600
    )
```

引擎固定代码提交和镜像，注入源码，执行配置中保留的实例初始化、启动、诊断和版本检查，跳过可能写入业务数据的 `verify`。启动超时或检查失败时回收沙箱。成功后返回 OpenSandbox 实例 ID，有效期从交付时开始，调用方负责续期或提前释放。私有仓库需传入 `git_credentials`。目前工作区不接收额外的项目输入。

## 试跑 cJSON

下面从 GitHub 拉取 [cJSON](https://github.com/DaveGamble/cJSON) 并运行测试。`--out` 需要一个尚不存在的目录。

```bash
repo=https://github.com/DaveGamble/cJSON.git
rev=6d9f2443ab071f86e5d9b43025a40929ec41c46c

repo2box build "$repo" --rev "$rev" --out ./runs/cjson \
  --goal "用 CMake 单线程编译 cJSON，启用 cJSON_Utils，运行全部测试"

repo2box inspect ./runs/cjson
```

`inspect` 会列出每一步的耗时、退出码和日志路径。打开 `rebuild.verify` 对应的日志，检查 CTest 是否跑完了 22 项测试（默认 19 项，`cJSON_Utils` 另加 3 项）。

```text
100% tests passed, 0 tests failed out of 22
```

结果显示“可复用”后，保留本地镜像和 `runs/cjson` 目录。其他成员在同一台构建主机上可以跳过 OpenCode，直接重建环境并运行原来的测试。重建时仍需能获取源码、依赖和项目要求的外部输入。

```bash
repo2box build "$repo" --rev "$rev" --baseline ./runs/cjson --no-agent
```

也可以在同一份代码上比较升级编译器前后的测试结果。

```bash
repo2box upgrade --baseline ./runs/cjson --instruction "把 GCC 升级到 14"
```

## 使用本地仓库

`build` 也接受本地 Git 仓库路径。默认读取 `HEAD`，未提交的修改不会进入沙箱。仓库已有 `.devcontainer/devcontainer.json` 时，可以跳过模型，直接运行指定的命令。

```bash
targets=$(mktemp)
echo '[{"run":"make test"}]' > "$targets"
repo2box build ./my-project --no-agent --targets "$targets"
```

目前支持 `image` 和 Dockerfile，暂不支持 Compose 和 Features。默认每次构建限时 10 分钟，可用 `--timeout` 指定秒数。

## 自定义配置

[默认配置](src/repo2box/config/) 随包安装。要延长构建时间，只需在 `~/.config/repo2box/runtime.toml` 中写入

```toml
[engine]
timeout_seconds = 1200
```

同一目录下的 `discovery.toml` 和 `log_limits.toml` 也只需写出要改的字段。命令行参数优先于环境变量，环境变量优先于用户配置。

如果本次任务已使用 OpenCode，Repo2Box 会在总时限内留出最多 30 秒让它补充摘要。将 `[engine]` 下的 `summary_timeout_seconds` 设为 `0`，即可只用本地执行记录生成摘要。

要调整构建策略，把 [plan.md](src/repo2box/config/prompt/plan.md) 复制到 `~/.config/repo2box/prompt/plan.md` 后编辑即可。其他提示词继续使用包内版本。

## 开发

在已配置 OpenSandbox 的 Linux 主机上，使用本地已有镜像运行 `.venv/bin/python scripts/check_prebuild.py --image python:3.12-slim`。该检查使用固定的智能体响应和真实 Docker、OpenSandbox，核对四次启动的安装标识和实例隔离，结束时清理测试沙箱与测试镜像标签。

```bash
uv run pytest -q
uv run ruff check src tests scripts
```

[MIT License](LICENSE)
