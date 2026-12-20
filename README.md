# Repo2Box

Repo2Box 是一个命令行工具，用 [OpenCode](https://opencode.ai/) 为 Git 仓库生成 [Dev Container](https://containers.dev/) 配置，并在干净的沙箱里验证它。

```bash
# 生成环境配置并运行测试
repo2box build ./my-project --goal "跑通单元测试" --out ./runs/first

# 用同一份配置重跑，不调用模型
repo2box build ./my-project --baseline ./runs/first --no-agent
```

第一次构建会在两个独立的沙箱里运行同一组测试。这样能发现漏写进配置的依赖和初始化步骤。两次都通过后，Repo2Box 才会把这份配置标记为可复用。

生成的配置、脚本和日志保存在 `./runs/first`。任务结束后沙箱自动回收，原仓库保持不变。

## 安装

在装有 Git、Python 3.12+ 和 [uv](https://docs.astral.sh/uv/) 的 Linux 主机上运行。

```bash
git clone https://github.com/shuyuHU328/Repo2Box.git
cd Repo2Box
uv sync --locked
source .venv/bin/activate
repo2box --help
```

构建前，安装 Docker 和 Buildx，按 [OpenSandbox 快速入门](https://open-sandbox.ai/getting-started/) 启动服务。选择 Docker 后端，让 OpenSandbox 和 Repo2Box 使用同一个 Docker Engine，这样沙箱才能找到本地构建的镜像。

Repo2Box 默认连接 `http://localhost:8080`。服务启用鉴权时，设置 `OPEN_SANDBOX_API_KEY`。其他地址可用 `OPEN_SANDBOX_DOMAIN`（主机名和端口）和 `OPEN_SANDBOX_PROTOCOL` 指定。

## 试跑 cJSON

先指定 OpenCode 镜像，再配置一个支持工具调用和流式输出的 OpenAI 兼容接口。

```bash
export REPO2BOX_OPENCODE_IMAGE=ghcr.io/anomalyco/opencode:2.6.5
repo2box configure-model
```

按提示输入 Base URL、模型 ID 和 API Key。密钥以明文保存在 `~/.config/repo2box/model.json`，文件权限为 `600`。

> OpenCode 会读取源码，命令输出也可能发送给模型服务商。请只运行可信且允许发送给模型的项目。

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

保留本地镜像和 `runs/cjson` 目录，下次在同一台机器上就能跳过 OpenCode，直接重跑测试。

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

## 开发

```bash
uv run pytest -q
uv run ruff check src tests
```

[MIT License](LICENSE)
