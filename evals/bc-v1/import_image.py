"""Docker Hub 直连超时后的单题材料准备。仅处理本次日程中下一题，通过系统已配置的本机环回代理匿名取公开层。"""

from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from hashlib import sha256
import gzip
import io
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tarfile
from tempfile import TemporaryDirectory
import time
from uuid import uuid4

from filelock import FileLock
import httpx

sys.path.insert(0, str(Path(__file__).resolve().parent))
import registry as r
import batches as b
import dispatch as host

REGISTRY = "https://registry-1.docker.io/v2/"  # 镜像元数据、配置和公开的原始层。
MEDIA = ", ".join(("application/vnd.oci.image.index.v1+json", "application/vnd.docker.distribution.manifest.list.v2+json",
                   "application/vnd.docker.distribution.manifest.v2+json", "application/vnd.oci.image.manifest.v1+json"))
CDN = {"production.cloudfront.docker.com", "production.cloudflare.docker.com"}  # 仅接收官方 HTTPS 重定向。
CACHE = r.HOME / "public-layers"  # 仅复用本次领取的共享层，按摘要命名。
SHARED = {"39a945af", "fd3f0108", "07902703"}  # 本轮共同的三个基础层的前缀，实际使用前校验完整 SHA。


def fingerprint(raw):
    """返回配置、清单或层的原始字节 raw 对应的 Docker 格式摘要。"""
    return "sha256:" + sha256(raw).hexdigest()


def checked(digest):
    """校验 digest 仅含 sha256 与 64 位十六进制，返回可作为本地文件名的纯摘要。"""
    r.require(re.fullmatch("sha256:[a-f0-9]{64}", digest), "层摘要异常")
    return digest[7:]


def space():
    """每个写入阶段确认容量与原锁仍允许继续，不启动模型。"""
    b.check_health()
    r.images.operational()


class PublicImage:
    """单份匿名 Docker Hub 会话。令牌限定公开仓库的 pull 权限，只用于 registry-1.docker.io。"""

    def __init__(self, client, repo):
        """用仅走环回代理的 client 获取 repo 的短期公开读取授权，任何响应异常直接终止。"""
        self.client = client  # 临时无 Cookie、无系统环境凭据的 HTTPS 客户端。
        self.base = REGISTRY + repo + "/"  # 固定在预检中的公开仓库。
        response = client.get("https://auth.docker.io/token", params={
            "service": "registry.docker.io", "scope": f"repository:{repo}:pull"})
        response.raise_for_status()
        self.headers = {"Authorization": "Bearer " + response.json()["token"]}  # 不保存到磁盘，不向 CDN 转发。

    def manifest(self, expected):
        """锁定与预检 expected 对应的 Linux amd64 配置，返回清单、原始配置和解压后的层指纹。"""
        headers = self.headers | {"Accept": MEDIA}
        response = self.client.get(self.base + "manifests/latest", headers=headers)
        response.raise_for_status()
        manifest = response.json()
        if "manifests" in manifest:
            entry, = [i for i in manifest["manifests"] if i["platform"]["os"] == "linux"
                      and i["platform"]["architecture"] == "amd64"]
            checked(entry["digest"])
            response = self.client.get(self.base + "manifests/" + entry["digest"], headers=headers)
            response.raise_for_status()
            r.require(fingerprint(response.content) == entry["digest"], "子清单指纹异常")
            manifest = response.json()
        r.require(manifest["schemaVersion"] == 2 and manifest["config"]["digest"] == expected
                  and 0 < manifest["config"]["size"] <= 8*1024**2, "官方配置与预检不一致")
        with closing(self.blob(expected)) as response:
            raw = response.read()
        r.require(fingerprint(raw) == expected and len(raw) == manifest["config"]["size"], "配置指纹异常")
        config = json.loads(raw)
        diffs = config["rootfs"]["diff_ids"]
        r.require(config["os"] == "linux" and config["architecture"] == "amd64"
                  and len(diffs) == len(manifest["layers"]) and 0 < len(diffs) < 100, "平台或层数异常")
        for layer in manifest["layers"]:
            checked(layer["digest"])
            r.require(0 < layer["size"] < 4*1024**3 and layer["mediaType"].endswith(("tar.gzip", "tar+gzip")),
                      "不接受外部层或未知格式")
        return manifest, raw, diffs

    def blob(self, digest, start=0):
        """为已核对的 digest 打开流，start 是已下载字节数。只允许跳转到官方 CDN，调用方须关闭。"""
        checked(digest)
        extra = {"Range": f"bytes={start}-"} if start else {}
        url = self.base + "blobs/" + digest
        resp = self.client.send(self.client.build_request("GET", url, headers=self.headers | extra), stream=True)
        if resp.is_redirect:
            resp.close()
            target = httpx.URL(resp.headers["location"])
            r.require(target.scheme == "https" and target.host in CDN and not target.userinfo
                      and target.port in (443, None), "不允许的镜像 CDN")
            resp = self.client.send(self.client.build_request("GET", target, headers=extra), stream=True)
        if resp.status_code not in (200, 206):
            resp.close()
            raise RuntimeError(f"公开层下载失败 {resp.status_code}")
        return resp

    def fetch(self, folder, layer):
        """将 layer 下载到 folder 或本轮共享层目录，部分传输最多续传四次，返回已核对的文件路径。"""
        space()
        name = checked(layer["digest"])
        path = (CACHE if name[:8] in SHARED else folder) / name
        r.require(path.resolve() == path and not path.is_symlink(), "层路径异常")
        if not path.exists():
            partial = folder / (name + ".part")
            for attempt in range(5):
                try:
                    start = partial.stat().st_size if partial.exists() else 0
                    with closing(self.blob(layer["digest"], start)) as stream:
                        resume = stream.status_code == 206
                        if resume:
                            r.require(stream.headers["content-range"].startswith(f"bytes {start}-"), "续传范围错误")
                        with partial.open("ab" if resume else "wb") as out:
                            for data in stream.iter_raw(2**20):
                                r.require(out.tell()+len(data) <= layer["size"], "超出清单声明")
                                out.write(data)
                    r.require(partial.stat().st_size == layer["size"], "层截断")
                    break
                except (httpx.TransportError, RuntimeError):
                    if attempt == 4:
                        raise
                    time.sleep(3*(attempt+1))
                    space()
            r.require(disk_hash(partial) == name, "镜像层压缩指纹异常")
            partial.rename(path)
        r.require(path.stat().st_size == layer["size"] and disk_hash(path) == name, "公开层受损")
        if layer["size"] > 2**20:
            print("verified MiB", layer["size"] // 2**20, flush=True)
        return path


def disk_hash(path):
    """对本轮文件 path 分块计算压缩数据摘要，避免大文件占满内存。"""
    signature = sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(2**20), b""):  # 每次取一 MiB。
            signature.update(chunk)
    return signature.hexdigest()


def add_bytes(out, name, raw):
    """仅将本机生成的确定名称 name 及内容 raw 写入临时归档 out，不将层展开到宿主机。"""
    entry = tarfile.TarInfo(name)
    entry.size = len(raw)
    out.addfile(entry, io.BytesIO(raw))


def bundle(target, image_id, raw, paths, diffs):
    """组装无标签归档 target。配置 raw 须对应 image_id，逐个校验路径 paths 与配置绑定的 diffs。"""
    config = checked(image_id) + ".json"
    layers = []
    with tarfile.open(target, "x") as archive:
        add_bytes(archive, config, raw)
        for i, (path, expected) in enumerate(zip(paths, diffs, strict=True)):
            space()
            digest = sha256()
            size = 0
            with gzip.open(path, "rb") as stream:
                while chunk := stream.read(2**20):
                    size += len(chunk)
                    r.require(size <= 10*1024**3, "解压层过大")
                    digest.update(chunk)
            r.require(digest.hexdigest() == checked(expected), "解压层与预检配置不符")
            r.require(shutil.disk_usage(r.ROOT).free - size > 18*1024**3, "打包空间不足")
            entry = tarfile.TarInfo(f"{i:03d}/layer.tar")
            entry.size = size
            with gzip.open(path, "rb") as stream:
                archive.addfile(entry, stream)
            layers.append(entry.name)
        add_bytes(archive, "manifest.json", json.dumps([dict(Config=config, RepoTags=[], Layers=layers)]).encode())


def prepare(index):
    """严格只为下一项 index 准备材料。原登记和执行器不变，接入点仅在独立下载进程实例生效。"""
    spec = host.schedule("combo")["combo"]
    b.phase_gate("combo")
    space()
    public = host.d.Publication.model_validate_json(host.d.PUBLIC.read_bytes())
    host.check_records(public, r.read(r.PLAN))
    r.require(public.started == public.batches[0].finished == index and public.state == "stopped"
              and index in range(0, 48, 2), "不在已核对的停止位置")
    for n, item in enumerate(spec["slots"]):
        slot = r.TRIALS / item["run"]
        r.require(all((slot / f).is_file() == (n < index) for f in ("worker.json","result.json","requests.jsonl")),
                  "试次已有发单或尚未收齐")
    key = spec["slots"][index]["case"]
    expected = r.materials.material(key)[0]["image_id"]
    tag = r.materials.tag_for(key)
    proxy = os.environ["BC_PUBLIC_REGISTRY_PROXY"]
    r.require(re.fullmatch(r"http://127\.0\.0\.1:[0-9]{1,5}", proxy), "仅允许已配置的环回代理")
    r.require(CACHE.resolve() == CACHE, "缓存越界")
    CACHE.mkdir(exist_ok=True)
    images = r.shared("materials")  # 仅供当前进程使用独立的镜像准备方式，其余仍走原锁和持有登记。
    images.HOME, images.DATA = r.HOME, r.images.DATA

    def acquire(label, directory):
        """为已加锁目录 directory 下载单个 label，阻止覆盖任何现有标签或镜像，导入后返回真实配置摘要。"""
        r.require(label == tag and images.identity(expected) is None, "本机已有同 ID 的镜像，禁止认领")
        with TemporaryDirectory(dir=r.HOME, prefix="import-") as temporary, httpx.Client(
            proxy=proxy, timeout=90, follow_redirects=False, trust_env=False
        ) as client:
            folder = Path(temporary)
            image = PublicImage(client, tag.split(":")[0])
            manifest, raw, diffs = image.manifest(expected)
            print("configuration verified", key, expected[:16], flush=True)
            distinct = {x["digest"]: x for x in manifest["layers"]}
            with ThreadPoolExecutor(max_workers=3) as pool:
                jobs = {k: pool.submit(image.fetch, folder, v) for k, v in distinct.items()}
                paths = [jobs[x["digest"]].result() for x in manifest["layers"]]
            target = folder / "official.tar"
            bundle(target, expected, raw, paths, diffs)
            space()
            r.require(images.identity(tag) is None and images.identity(expected) is None, "导入前本机状态变化")
            entry = uuid4().hex
            images.put(directory / f"import-{entry}.json", dict(tag=tag, image_id=expected, absent=True,
                                                              layers=len(paths), checked=True))
            print("layers verified", len(paths), flush=True)
            subprocess.run(["docker","image","load","--quiet","-i",str(target)], check=True, timeout=720,
                           stdout=subprocess.DEVNULL)
            r.require(images.identity(expected) == expected and images.identity(tag) is None, "本机导入不符")
            subprocess.run(["docker","image","tag",expected,tag], check=True, timeout=35)
            r.require(images.identity(tag) == expected, "本机镜像与证书不符")
            return expected

    images.acquire = acquire
    r.require(images.lifecycle(key, expected) == expected, "镜像预检未完成")
    print("prepared", key, flush=True)


if __name__ == "__main__":
    try:
        with FileLock(str(r.HOME / "dispatch.lock"), timeout=0):
            prepare(int(sys.argv[1]))
    except Exception as exc:
        # 不在报错中打印临时令牌、请求地址或签名。只给出故障阶段和可判断的状态。
        import traceback
        print(type(exc).__name__, [(Path(f.filename).name, f.lineno)
              for f in traceback.extract_tb(exc.__traceback__) if f.filename.endswith("import_image.py")],
              str(exc)[:110] if type(exc) in (RuntimeError, ValueError) and str(exc).startswith("公开层") else "")
        raise SystemExit(2) from None

