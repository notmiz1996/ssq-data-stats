"""本地离线生成登录二维码（单个纯 Python 依赖 segno，不访问外部服务）。"""

from __future__ import annotations

from pathlib import Path


class QRCodeError(Exception):
    """二维码生成失败。"""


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
