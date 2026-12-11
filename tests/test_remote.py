import io
import tarfile

import pytest

from pasar import remote


def _tar(path, members):
    with tarfile.open(path, "w") as tar:
        for name, kind, value in members:
            info = tarfile.TarInfo(name)
            if kind == "file":
                info.size = len(value)
                tar.addfile(info, io.BytesIO(value))
            else:
                info.type, info.linkname = kind, value
                tar.addfile(info)
    return path


@pytest.mark.parametrize("members", [
    [("../escape.txt", "file", b"x")],
    [("/tmp/escape.txt", "file", b"x")],
    [("link", tarfile.SYMTYPE, "../.."), ("link/escape.txt", "file", b"x")],
    [("link", tarfile.SYMTYPE, "/etc")],
    [("hard", tarfile.LNKTYPE, "../escape.txt")],
    [("big.bin", "file", b"x" * 2048)],
])
def test_extract_refuses_anything_that_leaves_the_directory_or_the_limit(tmp_path, members):
    dest = tmp_path / "box" / "work"
    with pytest.raises(remote.BundleRejected):
        remote.extract(_tar(tmp_path / "b.tar", members), dest, max_bytes=1024)
    assert not (tmp_path / "escape.txt").exists() and not (tmp_path / "box" / "escape.txt").exists()
