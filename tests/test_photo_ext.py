"""Telegram 压缩图片(photo)没有 document,doc_mime 以前返回 "" → 存成 .bin。"""
import sys
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from src.queue_worker import EXT_BY_MIME, doc_mime  # noqa: E402


def main():
    photo_msg = SimpleNamespace(document=None, photo=SimpleNamespace(id=1))
    assert doc_mime(photo_msg) == "image/jpeg", doc_mime(photo_msg)
    assert EXT_BY_MIME["image/jpeg"] == ".jpg"

    doc_msg = SimpleNamespace(
        document=SimpleNamespace(mime_type="video/mp4"), photo=None,
    )
    assert doc_mime(doc_msg) == "video/mp4"

    empty_doc = SimpleNamespace(document=SimpleNamespace(mime_type=""), photo=None)
    assert doc_mime(empty_doc) == ""

    plain = SimpleNamespace(document=None, photo=None)
    assert doc_mime(plain) == ""

    print("ALL PHOTO EXT TESTS PASSED")


if __name__ == "__main__":
    main()
