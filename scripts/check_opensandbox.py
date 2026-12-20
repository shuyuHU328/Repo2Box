"""Check the configured OpenSandbox health endpoint without starting any services."""

import sys

import httpx

from repo2box.settings import ConfigError, load_runtime


def main() -> int:
    try:
        config = load_runtime().opensandbox
    except ConfigError as exc:
        print(f"无法读取 Repo2Box 配置。{exc}", file=sys.stderr)
        return 1

    url = f"{config.protocol}://{config.domain}/health"
    try:
        response = httpx.get(url, timeout=5, follow_redirects=False, trust_env=False)
    except (httpx.RequestError, httpx.InvalidURL):
        print(
            f"无法连接 {url}。请确认 OpenSandbox Server 已启动，并检查 OPEN_SANDBOX_DOMAIN。",
            file=sys.stderr,
        )
        return 1

    if response.status_code != 200:
        print(
            f"OpenSandbox 健康检查失败。{url} 返回 HTTP {response.status_code}。", file=sys.stderr
        )
        return 1
    try:
        body = response.json()
    except ValueError:
        body = None
    if not isinstance(body, dict) or body.get("status") != "healthy":
        print(f"{url} 未返回预期的健康状态。请检查服务和端口。", file=sys.stderr)
        return 1

    print(f"OpenSandbox 健康检查通过。{url}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
