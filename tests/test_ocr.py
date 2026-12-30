import subprocess
import sys

import pytest

from phonectl import ocr


class _Vision:
    """_recognize that fails with the e5rt error until the cache is rebuilt."""

    def __init__(self, monkeypatch, returncode=0, stderr=b""):
        self.broken = True
        self.rebuilds = []
        self.result = (returncode, stderr)
        monkeypatch.setattr(ocr, "_recognize", self.recognize)
        monkeypatch.setattr(ocr.subprocess, "run", self.run)

    def recognize(self, png, width, height, find=""):
        if self.broken:
            raise ocr.ModelCacheError("text recognition failed: e5rtError")
        return [{"t": find}]

    def run(self, args, input, **kwargs):
        self.rebuilds.append((args, input))
        self.broken = self.result[0] != 0
        return subprocess.CompletedProcess(args, self.result[0], b"", self.result[1])


def test_lost_model_cache_is_rebuilt_and_the_read_retried(monkeypatch):
    vision = _Vision(monkeypatch)
    assert ocr.recognize(b"png", 10, 10, "OK") == [{"t": "OK"}]
    assert vision.rebuilds == [([sys.executable, "-m", "phonectl.ocr"], b"png")]


def test_failed_rebuild_says_why(monkeypatch):
    _Vision(monkeypatch, returncode=1, stderr=b"Traceback\nRuntimeError: disk full\n")
    with pytest.raises(RuntimeError, match="models failed: RuntimeError: disk full"):
        ocr.recognize(b"png", 10, 10)


def test_other_failures_do_not_rebuild(monkeypatch):
    vision = _Vision(monkeypatch)

    def bad_image(*a):
        raise RuntimeError("text recognition failed: bad image")

    monkeypatch.setattr(ocr, "_recognize", bad_image)
    with pytest.raises(RuntimeError, match="bad image"):
        ocr.recognize(b"png", 10, 10)
    assert vision.rebuilds == []
