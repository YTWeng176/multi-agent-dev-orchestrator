"""用户截图的本机交接，不把附件写入业务仓库。"""

import base64
import binascii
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


def store_image_data(directory, data, suffix):
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    if directory.resolve() != directory or directory.stat().st_uid != os.getuid():
        raise ValueError("附件目录必须是当前用户自己的本机目录")
    target = directory / (hashlib.sha256(data).hexdigest() + suffix)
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
    return str(target)


def store_images(directory, values):
    paths = []
    for value in values:
        source = image_path(value)
        paths.append(store_image_data(directory, source.read_bytes(), source.suffix.lower()))
    return list(dict.fromkeys(paths))


def human_image_sources(payload):
    """识别人类消息的显式路径与 Claude 原生粘贴图片伴随记录。"""
    session = payload.get('session_id')
    try:
        if str(uuid.UUID(session)) != session:
            return {}
        transcript = Path(payload['transcript_path'])
        if transcript.stem != session:
            return {}
        records = transcript.read_text(encoding='utf-8').splitlines()
    except (OSError, ValueError, TypeError, KeyError, AttributeError):
        return {}
    paths = {}
    human_turns = {}
    for line in records:
        try:
            item = json.loads(line)
            message = item.get('message', {})
            if (item.get('type') != 'user' or message.get('role') != 'user'
                    or item.get('sessionId') != session or item.get('isSidechain')):
                continue
            content = message.get('content')
            blocks = content if isinstance(content, list) else [{'type': 'text', 'text': content}]
            if item.get('isMeta'):
                parent = human_turns.get(item.get('parentUuid'))
                if (not parent or item.get('turnCompanion') is not True or item.get('rowSource') != 'local'
                        or not item.get('promptId') or item['promptId'] != parent[0]):
                    continue
                for block in blocks:
                    if isinstance(block, dict) and block.get('type') == 'text':
                        for row in (block.get('text') or '').splitlines():
                            match = re.fullmatch(r"\[Image: source: (/.+)\]", row.strip())
                            if match and Path(match[1]).suffix.lower() in IMAGE_SUFFIXES:
                                paths[match[1]] = parent[1]
                if item.get('uuid'):
                    human_turns[item['uuid']] = parent
                continue
            if not (item.get('origin', {}).get('kind') == 'human'
                    or (item.get('promptSource') == 'typed' and item.get('turnOrigin') == 'human')):
                continue
            native = [block['source'] for block in blocks if isinstance(block, dict)
                      and block.get('type') == 'image' and isinstance(block.get('source'), dict)
                      and block['source'].get('type') == 'base64']
            if native and item.get('uuid') and item.get('promptId'):
                human_turns[item['uuid']] = (item['promptId'], native)
            for block in blocks:
                if not isinstance(block, dict) or block.get('type') != 'text':
                    continue
                body = block.get('text') or ''
                for row in body.splitlines():
                    candidate = row.strip().strip('"' + "'" + '`')
                    if candidate.startswith('/') and Path(candidate).suffix.lower() in IMAGE_SUFFIXES:
                        paths.setdefault(candidate, None)
                for match in re.finditer(r"""["'`](\/[^\n"'`]+?\.(?:png|jpe?g|webp|gif))["'`]|(?<!\S)(\/[^\s"'`]+?\.(?:png|jpe?g|webp|gif))(?=\s|$)""", body, re.I):
                    paths.setdefault(match.group(1) or match.group(2), None)
        except (ValueError, TypeError, AttributeError):
            continue
    return paths


def human_images(payload):
    return list(human_image_sources(payload))


def native_image_data(source, images):
    suffixes = {'image/png': '.png', 'image/jpeg': '.jpg', 'image/webp': '.webp', 'image/gif': '.gif'}
    candidates = []
    for image in images:
        suffix = suffixes.get(image.get('media_type'))
        if not suffix:
            continue
        try:
            data = base64.b64decode(image.get('data') or '', validate=True)
        except (binascii.Error, ValueError, TypeError):
            continue
        if data:
            candidates.append((data, suffix))
    if len(images) == 1 and len(candidates) == 1:
        return candidates[0]
    # 多张图时仅用原生图片内容与磁盘内容匹配，避免错配或读取其他文件。
    try:
        actual = image_path(source).read_bytes()
    except (OSError, ValueError):
        return None
    return next((candidate for candidate in candidates if candidate[0] == actual), None)


def check_staged_image(value, workspace):
    path = image_path(value)
    if (path != Path(value) or path.parents[2:3] != (workspace / '.dev-agents-attachments',)
            or not re.fullmatch(r"[0-9a-f]{64}", path.parent.name)
            or hashlib.sha256(path.read_bytes()).hexdigest() != path.stem):
        raise ValueError("请单独执行带 --attachment 的调度命令，由总管 Hook 核验用户图片并交接副本")


def stage_user_image(payload, requested, workspace, sources=None):
    if not isinstance(requested, str):
        return None
    directory = workspace / '.dev-agents-attachments' / str(payload.get('session_id'))
    for source, native in (sources if sources is not None else human_image_sources(payload)).items():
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
                if native is not None:
                    image = native_image_data(source, native)
                    if not image and not Path(source).exists() and bucket.resolve() == bucket:
                        retained = [path for path in bucket.glob('*') if path.is_file() and not path.is_symlink()]
                        if len(retained) == 1:
                            image = native_image_data(retained[0], native)
                    if image:
                        return store_image_data(bucket, *image)
                    continue
                return store_images(bucket, [source])[0]
            except FileNotFoundError:
                retained = [path for path in bucket.glob('*') if path.is_file() and not path.is_symlink()] if bucket.resolve() == bucket else []
                if len(retained) == 1:
                    return str(image_path(retained[0]))
        except (OSError, ValueError, RuntimeError):
            continue
    return None
