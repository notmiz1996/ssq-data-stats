"""本地离线生成登录二维码（单个纯 Python 依赖 segno，不访问外部服务）。"""

from __future__ import annotations

import base64
import io
from pathlib import Path


class QRCodeError(Exception):
    """二维码生成失败。"""


def login_qr_png_bytes(url: str) -> bytes:
    """在内存中把完整 URL 生成 PNG 二维码，返回字节（不落盘）。

    参数与 ``save_login_qr`` 的 PNG 输出保持一致：error="m"、scale=10、border=4。
    管理后台用它在同一次响应里内嵌二维码，不在仓库或磁盘留下文件。
    """
    try:
        import segno
    except ImportError as exc:  # pragma: no cover - requirements 已固定 segno
        raise QRCodeError(
            "生成二维码需要安装 segno，请执行 pip install -r requirements.txt。"
        ) from exc

    buffer = io.BytesIO()
    try:
        qr = segno.make(url, error="m")
        qr.save(buffer, kind="png", scale=10, border=4)
    except (OSError, ValueError) as exc:
        raise QRCodeError(f"二维码生成失败：{exc}") from exc
    return buffer.getvalue()


def login_qr_data_uri(url: str) -> str:
    """返回 PNG 二维码的 data URI（``data:image/png;base64,...``）。"""
    encoded = base64.b64encode(login_qr_png_bytes(url)).decode("ascii")
    return f"data:image/png;base64,{encoded}"


def save_login_qr(url: str, path: str | Path) -> Path:
    """把完整登录 URL 原样编码为 PNG 或 SVG 二维码文件，返回文件路径。"""
    output = Path(path)
    if not str(output).strip():
        raise QRCodeError("二维码文件路径不能为空。")
    suffix = output.suffix.lower()
    if suffix not in (".png", ".svg"):
        raise QRCodeError(
            "二维码文件扩展名必须是 .png 或 .svg（例如 login-qr.png）。"
        )
    try:
        import segno
    except ImportError as exc:  # pragma: no cover - requirements 已固定 segno
        raise QRCodeError(
            "生成二维码需要安装 segno，请执行 pip install -r requirements.txt。"
        ) from exc

    try:
        output.parent.mkdir(parents=True, exist_ok=True)
        qr = segno.make(url, error="m")
        # 由文件扩展名决定 PNG / SVG；scale 放大便于微信发送或打印。
        qr.save(str(output), scale=10, border=4)
    except (OSError, ValueError) as exc:
        raise QRCodeError(f"二维码文件写入失败：{exc}") from exc
    return output
