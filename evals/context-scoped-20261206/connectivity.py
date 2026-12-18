"""仅检查 ECNU 官方 TLS、请求路由和项目凭据可用性，不发送模型调用。"""

import asyncio
import json
import socket
import ssl
import sys
import time

import httpx
import certifi


def windows_route():
    """读取用户已启用的固定本机代理；拒绝远程代理、PAC、认证串和意外端口，返回官方 TLS 的公开根信任配置。"""
    import winreg
    with winreg.OpenKey(winreg.HKEY_CURRENT_USER, r"Software\Microsoft\Windows\CurrentVersion\Internet Settings") as settings:
        enabled = winreg.QueryValueEx(settings, "ProxyEnable")[0]
        address = winreg.QueryValueEx(settings, "ProxyServer")[0]
    if not enabled or address != "127.0.0.1:7897":
        raise ValueError("本机网络配置已经变化")
    return {"proxy": "http://" + address, "verify": ssl.create_default_context(cafile=certifi.where())}


async def check(key: str, *, directory_only: bool = False, system_route: bool = False) -> bool:
    """验证官方模型目录及未授权的空请求；key 只用于目录查询，输出只含状态、异常分类及系统错误码。"""
    base = "https://chat.ecnu.edu.cn/open/api/v1/"
    results = []
    for route in (("models",) if directory_only else ("models", "chat/completions")):
        try:
            options = windows_route() if system_route else {"verify": ssl.create_default_context()}
            transport = httpx.AsyncHTTPTransport(**options, trust_env=False, retries=0)
            async with httpx.AsyncClient(transport=transport, trust_env=False, timeout=15, follow_redirects=False) as client:
                if route == "models":
                    r = await client.get(base + route, headers={"Authorization": "Bearer " + key})
                    ok = r.status_code == 200 and any(x.get("id") == "ecnu-max" for x in r.json().get("data", []))
                else:
                    r = await client.post(base + route, json={})
                    ok = r.status_code in {400,401,403,422}
                results.append(ok)
                print(json.dumps({"route": route, "status": r.status_code, "ok": ok}), flush=True)
        except Exception as error:
            cause = error
            chain = []
            while cause and len(chain) < 6:
                chain.append([type(cause).__name__, getattr(cause, "errno", None), getattr(cause, "winerror", None)])
                cause = cause.__cause__ or cause.__context__
            results.append(False)
            print(json.dumps({"route": route, "errors": chain}), flush=True)
    return all(results)


if __name__ == "__main__":
    token = "public-route-check" if "--public" in sys.argv else sys.stdin.readline().strip()
    if "--compare" in sys.argv:
        started = time.monotonic()
        print("initial", flush=True)
        asyncio.run(check(token))
        from resume import ObservedTransport
        normal_transport = httpx.AsyncHTTPTransport
        print("dns", socket.gethostbyname("chat.ecnu.edu.cn"), flush=True)
        for factory, transport in ((asyncio.ProactorEventLoop, normal_transport),
                                   (asyncio.SelectorEventLoop, ObservedTransport)):
            httpx.AsyncHTTPTransport = transport
            print(factory.__name__, transport.__name__, flush=True)
            asyncio.run(check(token), loop_factory=factory)
        try:
            with httpx.Client(trust_env=False, verify=ssl.create_default_context(), timeout=10) as client:
                r = client.get("https://chat.ecnu.edu.cn/open/api/v1/models", headers={"Authorization":"Bearer "+token})
                print("sync", r.status_code, "elapsed_seconds",round(time.monotonic()-started,2), flush=True)
        except httpx.HTTPError as error:
            print("sync", type(error).__name__, flush=True)
    else:
        sys.exit(0 if asyncio.run(check(token, directory_only="--windows-check" in sys.argv,
                                      system_route="--windows-check" in sys.argv)) else 2)
