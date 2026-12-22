"""用户截图的本机交接，不把附件写入业务仓库。"""

import hashlib
import json
import os
import re
import stat
import tempfile
import uuid
from pathlib import Path

IMAGE_SUFFIXES = {'.png', '.jpg', '.jpeg', '.webp', '.gif'}


def image_path(value):
    path = Path(value).expanduser()
    if not path.is_absolute() or path.suffix.lower() not in IMAGE_SUFFIXES or path.is_symlink():
        raise ValueError('附件必须是本机普通图片文件的绝对路径')
    path = path.resolve(strict=True)
    info = path.stat()
    if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid():
        raise ValueError('附件必须是当前用户拥有的普通图片文件')
    return path


def store_images(directory, values):
    if not values:
        return []
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    if directory.resolve() != directory or directory.stat().st_uid != os.getuid():
        raise ValueError("附件目录必须是当前用户自己的本机目录")
    paths = []
    for value in values:
        source = image_path(value)
        with source.open('rb') as stream:
            data = stream.read()
        name = hashlib.sha256(data).hexdigest() + source.suffix.lower()
        target = directory / name
        if target.is_symlink():
            raise ValueError("已有附件副本路径被重定向")
        if not target.exists():
            with tempfile.NamedTemporaryFile(dir=directory, delete=False) as stream:
                temp = Path(stream.name)
                try:
                    stream.write(data)
                    stream.flush()
                    os.replace(temp, target)
                finally:
                    temp.unlink(missing_ok=True)
        paths.append(str(target))
    return list(dict.fromkeys(paths))


def human_images(payload):
    """仅使用当前 Claude 会话的真实人类消息，不采信工具结果或模型自述。"""
    session = payload.get('session_id')
    try:
        if str(uuid.UUID(session)) != session:
            return []
        transcript = Path(payload['transcript_path'])
        if transcript.stem != session:
            return []
        records = transcript.read_text(encoding='utf-8').splitlines()
    except (OSError, ValueError, TypeError, KeyError, AttributeError):
        return []
    paths = []
    for line in records:
        try:
            item = json.loads(line)
            message = item.get('message', {})
            if (item.get('type') != 'user' or message.get('role') != 'user'
                    or item.get('sessionId') != session or item.get('isMeta') or item.get('isSidechain')
                    or not (item.get('origin', {}).get('kind') == 'human'
                            or (item.get('promptSource') == 'typed' and item.get('turnOrigin') == 'human'))):
                continue
            content = message.get('content')
            texts = [content] if isinstance(content, str) else [
                block.get('text', '') for block in content or [] if isinstance(block, dict) and block.get('type') == 'text']
            for body in texts:
                for row in body.splitlines():
                    candidate = row.strip().strip('\"\'`')
                    if candidate.startswith('/') and Path(candidate).suffix.lower() in IMAGE_SUFFIXES:
                        paths.append(candidate)
                paths.extend(match.group(1) or match.group(2) for match in re.finditer(
                    r'''["'`](\/[^\n"'`]+?\.(?:png|jpe?g|webp|gif))["'`]|(?<!\S)(\/[^\s"'`]+?\.(?:png|jpe?g|webp|gif))(?=\s|$)''', body, re.I))
        except (ValueError, TypeError, AttributeError):
            continue
    return list(dict.fromkeys(paths))


def stage_user_image(payload, requested, workspace):
    if not isinstance(requested, str):
        return None
    directory = workspace / '.dev-agents-attachments' / str(payload.get('session_id'))
    for source in human_images(payload):
        try:
            bucket = directory / hashlib.sha256(source.encode()).hexdigest()
            requested_path = Path(requested)
            if (requested_path.parent == bucket and bucket.resolve() == bucket
                    and re.fullmatch(r"[0-9a-f]{64}", requested_path.stem)
                    and requested_path.is_file() and not requested_path.is_symlink()):
                retained = image_path(requested)
                if hashlib.sha256(retained.read_bytes()).hexdigest() == retained.stem:
                    return str(retained)
            if requested_path.resolve() != Path(source).resolve():
                continue
            try:
                return store_images(bucket, [source])[0]
            except FileNotFoundError:
                retained = [path for path in bucket.glob('*') if path.is_file() and not path.is_symlink()] if bucket.resolve() == bucket else []
                if len(retained) == 1:
                    return str(image_path(retained[0]))
        except (OSError, ValueError, RuntimeError):
            continue
    return None
