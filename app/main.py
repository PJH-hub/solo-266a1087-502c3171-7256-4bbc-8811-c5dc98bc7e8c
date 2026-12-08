"""Flask 网页：上传两张版样 PNG，输出差异像素数与黑白差异图。"""

import os
import re
import secrets
import tempfile
import time

from flask import Flask, abort, render_template, request, send_file

from .compare import CompareError, compare_pngs
from .pngcodec import PNGError

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SAMPLES_DIR = os.path.join(BASE_DIR, "samples")
DIFF_DIR = os.environ.get(
    "PNGDIFF_DIR", os.path.join(tempfile.gettempdir(), "pngdiff_results")
)
DIFF_TTL_SECONDS = 3600  # 差异图保留时长
MAX_UPLOAD_BYTES = 128 * 1024 * 1024  # 两份上传合计上限

_TOKEN_RE = re.compile(r"^[0-9a-f]{32}$")


def _cleanup_diffs(now=None):
    """清理过期的差异图临时文件。"""
    now = time.time() if now is None else now
    try:
        names = os.listdir(DIFF_DIR)
    except OSError:
        return
    for name in names:
        if not name.endswith(".png"):
            continue
        path = os.path.join(DIFF_DIR, name)
        try:
            if now - os.path.getmtime(path) > DIFF_TTL_SECONDS:
                os.unlink(path)
        except OSError:
            pass


def create_app():
    app = Flask(__name__)
    app.config["MAX_CONTENT_LENGTH"] = MAX_UPLOAD_BYTES
    os.makedirs(DIFF_DIR, exist_ok=True)

    @app.get("/")
    def index():
        try:
            samples = sorted(
                f for f in os.listdir(SAMPLES_DIR) if f.endswith(".png")
            )
        except OSError:
            samples = []
        return render_template("index.html", samples=samples)

    @app.post("/compare")
    def compare():
        f1 = request.files.get("file1")
        f2 = request.files.get("file2")
        if not f1 or not f1.filename or not f2 or not f2.filename:
            return render_template("error.html", message="请同时选择两张 PNG 图。"), 400
        # 直接把上传流交给流式解码器：整份文件（含十几 MiB 的单个
        # IDAT）不读进内存，128 MiB 地址空间限额下也不会因驻留两份
        # 上传数据而耗尽内存。
        _cleanup_diffs()
        token = secrets.token_hex(16)
        diff_path = os.path.join(DIFF_DIR, token + ".png")
        try:
            with open(diff_path, "wb") as out:
                result = compare_pngs(f1.stream, f2.stream, out)
        except (PNGError, CompareError) as e:
            # 本次不给差异结果：删除不完整的差异文件
            try:
                os.unlink(diff_path)
            except OSError:
                pass
            return render_template("error.html", message=str(e)), 422
        total = result.width * result.height
        ratio = (result.diff_count / total * 100) if total else 0.0
        return render_template(
            "result.html",
            count=result.diff_count,
            width=result.width,
            height=result.height,
            total=total,
            ratio=f"{ratio:.4f}",
            token=token,
        )

    @app.get("/diff/<token>")
    def diff(token):
        if not _TOKEN_RE.match(token):
            abort(404)
        path = os.path.join(DIFF_DIR, token + ".png")
        if not os.path.isfile(path):
            abort(404)
        return send_file(
            path, mimetype="image/png", as_attachment=True, download_name="diff.png"
        )

    @app.get("/samples/<path:name>")
    def sample_file(name):
        safe = os.path.basename(name)
        if safe != name or not safe.endswith(".png"):
            abort(404)
        path = os.path.join(SAMPLES_DIR, safe)
        if not os.path.isfile(path):
            abort(404)
        return send_file(
            path, mimetype="image/png", as_attachment=True, download_name=safe
        )

    @app.errorhandler(413)
    def too_large(_e):
        return (
            render_template(
                "error.html",
                message=f"上传文件过大，合计上限 {MAX_UPLOAD_BYTES // (1024 * 1024)} MB。",
            ),
            413,
        )

    return app


app = create_app()

if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", "8000")))
