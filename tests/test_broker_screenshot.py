"""仅用本机临时合成的文字图片验证 Windows OCR。"""
import base64
import json
import os
from pathlib import Path
import shutil
import subprocess
from tempfile import TemporaryDirectory

import pytest


PS = shutil.which("powershell.exe")
pytestmark = pytest.mark.skipif(os.name != "nt" or not PS, reason="需要 Windows PowerShell 5.1")
SCRIPT = Path(__file__).parents[1] / "scripts" / "windows" / "read_broker_screenshot.ps1"


def _run(path, *options):
    proc = subprocess.run(
        [PS, "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass",
         "-File", str(SCRIPT), "-ImagePath", str(path), *options],
        capture_output=True, timeout=45, creationflags=subprocess.CREATE_NO_WINDOW,
    )
    assert proc.stdout, proc.stderr
    return proc.returncode, json.loads(proc.stdout)


def _synthetic_page(path):
    # 只创建合成文字，不打开现有图片或读取剪贴板。
    source = """
    $ErrorActionPreference = "Stop"
    Add-Type -AssemblyName System.Drawing
    $image = [Drawing.Bitmap]::new(1024, 620)
    $graphics = [Drawing.Graphics]::FromImage($image)
    $font = [Drawing.Font]::new("Microsoft YaHei", 28)
    try {
        $graphics.Clear([Drawing.Color]::White)
        $y = 10
        foreach ($text in @("净资产：10000.00", "可用资金：3000.00", "股票市值：7000.00",
                            "冻结资金：0.00", "总资产：99999.99", "更新时间 09:35")) {
            $graphics.DrawString($text, $font, [Drawing.Brushes]::Black, 10, $y)
            $y += 95
        }
        $image.Save($env:INSIGHT_TEST_PNG, [Drawing.Imaging.ImageFormat]::Png)
    } finally {
        $font.Dispose()
        $graphics.Dispose()
        $image.Dispose()
    }
    """
    command = base64.b64encode(source.encode("utf-16le")).decode("ascii")
    subprocess.run(
        [PS, "-NoProfile", "-NonInteractive", "-EncodedCommand", command],
        env={**os.environ, "INSIGHT_TEST_PNG": str(path)}, capture_output=True, check=True,
        timeout=30, creationflags=subprocess.CREATE_NO_WINDOW,
    )


def test_windows_ocr_creates_draft_only(tmp_path):
    with TemporaryDirectory(dir=tmp_path) as folder:
        path = Path(folder) / "test-资产 [1].png"
        _synthetic_page(path)
        status, result = _run(path)
        if status and result["error"].startswith("没有指定的 Windows OCR"):
            pytest.skip("未安装简体中文 OCR")
        assert status == 0, result
        assert result["status"] == "draft" and result["verified"] is False
        assert result["as_of"] is None and "net_assets" not in result
        assert "financing" in result["missing_or_ambiguous"]
        assert [x["amount"] for x in result["candidates"]["net_assets"]] == ["10000.00"], result
        assert result["candidates"]["available_cash"][0]["amount"] == "3000.00"
        assert result["time_lines"]
        assert set(Path(folder).iterdir()) == {path}
        status, error = _run(path, "-Language", "missing-OCR-language")
        assert status == 1 and "语言" in error["error"]
    assert not path.exists()


def test_windows_ocr_refuses_non_images_and_remote_paths(tmp_path):
    with TemporaryDirectory(dir=tmp_path) as folder:
        text = Path(folder) / "not-image.txt"
        text.write_text("not a screenshot", encoding="utf-8")
        for value in (text, r"\\invalid.example\share\sample.png"):
            status, result = _run(value)
            assert status == 1 and result["status"] == "error" and not result["verified"]
