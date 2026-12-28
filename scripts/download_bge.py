"""一键下载本地 512 维中文向量模型 BAAI/bge-small-zh-v1.5 (~95MB) 到 data/bge-small-zh/。
无需 PyTorch、无需显卡，纯 NumPy 本地毫秒推理，零 API Token 消耗！
"""
from __future__ import annotations

import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DST = ROOT / "data" / "bge-small-zh"
FILES = ["config.json", "vocab.txt", "model.safetensors"]
MIRRORS = [
    "https://modelscope.cn/models/BAAI/bge-small-zh-v1.5/resolve/master",
    "https://hf-mirror.com/BAAI/bge-small-zh-v1.5/resolve/main",
    "https://huggingface.co/BAAI/bge-small-zh-v1.5/resolve/main",
]


def download_one(filename: str) -> bool:
    target = DST / filename
    if target.exists() and target.stat().st_size > 100:
        print(f"[跳过] 已存在 {target}")
        return True
    for base in MIRRORS:
        url = f"{base}/{filename}"
        print(f"[下载] {url} ...")
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "Twin-Setup/6.0"})
            with urllib.request.urlopen(req, timeout=120) as r:
                target.write_bytes(r.read())
            print(f"[完成] {filename} ({target.stat().st_size / 1024 / 1024:.2f} MB)")
            return True
        except (urllib.error.URLError, TimeoutError, OSError) as e:
            print(f"[切换镜像] {base} 失败: {e}")
    return False


def main() -> int:
    DST.mkdir(parents=True, exist_ok=True)
    ok_all = all(download_one(f) for f in FILES)
    if ok_all:
        print("\n✅ 本地 512d BGE 中文向量模型已就绪！现在可直接双击 start.bat 启动。")
        return 0
    print("\n⚠️ 部分文件下载失败（程序会自动降级为字符相似度运行，也可稍后重跑本脚本）。")
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
