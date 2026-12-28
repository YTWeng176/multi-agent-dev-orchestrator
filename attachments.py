"""把明确指定的本机文件流式复制到任务目录，不读取聊天记录。"""
import hashlib
import os
from pathlib import Path
import tempfile


def store_files(directory, values):
    if not values:
        return []
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    if directory.resolve() != directory or directory.stat().st_uid != os.getuid():
        raise ValueError("附件目录必须是当前用户自己的本机目录")
    paths = []
    for value in values:
        source = Path(value).expanduser()
        if not source.is_file():
            raise ValueError(f"附件不存在或不是普通文件：{source}")
        digest = hashlib.sha256()
        with source.open("rb") as stream, tempfile.NamedTemporaryFile(dir=directory, delete=False) as out:
            tmp = Path(out.name)
            try:
                while chunk := stream.read(1024 * 1024):
                    digest.update(chunk)
                    out.write(chunk)
                out.flush()
                bucket = directory / digest.hexdigest()
                bucket.mkdir(mode=0o700, exist_ok=True)
                if bucket.is_symlink() or bucket.stat().st_uid != os.getuid():
                    raise ValueError("任务附件目录无效")
                target = bucket / source.name
                os.replace(tmp, target)
                paths.append(str(target))
            finally:
                tmp.unlink(missing_ok=True)
    return list(dict.fromkeys(paths))
