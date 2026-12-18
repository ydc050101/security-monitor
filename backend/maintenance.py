"""Read-only evidence audit and offline, verified backup/restore rehearsal.

python -m backend.maintenance --help
"""
import argparse
from contextlib import contextmanager
from datetime import datetime, timezone
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import sqlite3
import subprocess
import tempfile
import time
import uuid

ROOT = Path(__file__).resolve().parents[1]
MEDIA = re.compile(r'[0-9a-f]{12}\.(jpg|mp4)')


@contextmanager
def maintenance_lock(root, exclusive=False):
    directory = Path(root) / 'data'
    directory.mkdir(parents=True, exist_ok=True)
    with (directory / '.maintenance.lock').open('a') as lock:
        try:
            fcntl.flock(lock, (fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH) | fcntl.LOCK_NB)
        except BlockingIOError:
            raise RuntimeError('备份需要先停止监控与 Agent；服务启动需等待维护完成') from None
        yield


def readonly(path):
    path = Path(path)
    if path.is_symlink() or not path.is_file():
        raise ValueError('数据库不存在或是符号链接')
    return sqlite3.connect(path.resolve().as_uri() + '?mode=ro', uri=True, timeout=5)


def check_media(path):
    if path.suffix == '.jpg':
        try:
            from PIL import Image
            with Image.open(path) as image:
                image.verify()
            return 'ok'
        except ImportError:
            return 'unchecked'
        except (OSError, ValueError, SyntaxError):
            return 'corrupt'
    ffprobe = shutil.which('ffprobe')
    if not ffprobe:
        return 'unchecked'
    try:
        result = subprocess.run([ffprobe, '-v', 'error', '-select_streams', 'v:0',
            '-show_entries', 'stream=codec_name,width,height', '-of', 'json', str(path)],
            capture_output=True, timeout=10, check=False)
        streams = json.loads(result.stdout).get('streams', []) if result.returncode == 0 else []
        return 'ok' if any(s.get('width', 0) > 0 and s.get('height', 0) > 0 for s in streams) else 'corrupt'
    except subprocess.TimeoutExpired:
        return 'timeout'
    except (OSError, ValueError):
        return 'unchecked'


def audit_evidence(db_path, directory, deep=False):
    root = Path(directory)
    if not root.is_dir() or root.is_symlink():
        raise ValueError('证据目录不存在或是符号链接')
    counts = dict(events=0, referenced_files=0, available=0, missing=0, empty=0,
                  unsafe=0, corrupt=0, unchecked=0, timeout=0, pending=0, orphan_files=0)
    issues, referenced = [], set()
    with readonly(db_path) as db:
        for eid, snapshot, video, status in db.execute('SELECT id,snapshot,video,video_status FROM events'):
            counts['events'] += 1
            counts['pending'] += int(status == 'pending')
            for suffix, url in (('.jpg', snapshot), ('.mp4', video if status == 'ready' else '')):
                if not url:
                    continue
                counts['referenced_files'] += 1
                name = f'{eid}{suffix}'
                if not MEDIA.fullmatch(name):
                    result = 'unsafe'
                else:
                    referenced.add(name)
                    path = root / name
                    try:
                        result = ('unsafe' if path.is_symlink() else 'missing' if not path.is_file()
                                  else 'empty' if path.stat().st_size == 0
                                  else check_media(path) if deep else 'ok')
                    except OSError:
                        result = 'missing'
                if result == 'ok':
                    counts['available'] += 1
                else:
                    counts[result] += 1
                    if len(issues) < 100:
                        issues.append({'event_id': eid, 'media': suffix[1:], 'reason': result})
    for path in root.iterdir():
        if MEDIA.fullmatch(path.name) and not path.is_symlink() and path.is_file() and path.name not in referenced:
            counts['orphan_files'] += 1
    return {'observed_at': time.time(), 'mode': 'decode_probe' if deep else 'presence_and_size',
            'counts': counts, 'issues': issues, 'issues_truncated': sum(counts[k] for k in
            ('missing', 'empty', 'unsafe', 'corrupt', 'unchecked', 'timeout')) > len(issues),
            'note': '巡检不修改事件、不删除文件。快速巡检不证明录像可解码；深度巡检只检查图片结构与视频流元数据，不逐帧验证。'}


def digest(path):
    value = hashlib.sha256()
    with path.open('rb') as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b''):
            value.update(chunk)
    return value.hexdigest()


def legacy_writers(root):
    # Also guard against an already-running version predating maintenance locks.
    for proc in Path('/proc').iterdir():
        if not proc.name.isdigit() or int(proc.name) == os.getpid():
            continue
        try:
            if (proc / 'cwd').resolve() not in (root, root / 'backend'):
                continue
            args = (proc / 'cmdline').read_bytes().decode(errors='replace').split('\0')
            if any(a in ('app.py', 'app:app', 'backend.app:app', 'agent.service:app') for a in args):
                return True
        except OSError:
            continue
    return False


def backup(root, db_path, destination):
    root, db_path, destination = Path(root).resolve(), Path(db_path).resolve(), Path(destination).resolve()
    with maintenance_lock(root, exclusive=True):
        if legacy_writers(root):
            raise RuntimeError('检测到运行中的监控或 Agent，请停止后备份')
        destination.mkdir(parents=True, exist_ok=True, mode=0o700)
        target = destination / ('monitor-' + datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ') + '-' + uuid.uuid4().hex[:8])
        stage = Path(tempfile.mkdtemp(prefix='.backup-', dir=destination))
        try:
            graphs = db_path.with_suffix('.graph.sqlite3')
            sources = [(db_path, 'events.sqlite3')]
            if graphs.exists():
                sources.append((graphs, 'graph.sqlite3'))
            for source, name in sources:
                with readonly(source) as src, sqlite3.connect(stage / name) as dst:
                    src.backup(dst)
                    if dst.execute('PRAGMA integrity_check').fetchone()[0] != 'ok':
                        raise ValueError('数据库完整性检查失败')
                (stage / name).chmod(0o600)
            (stage / 'config').mkdir(mode=0o700)
            config_root = root / 'config'
            if config_root.is_symlink():
                raise ValueError('拒绝备份符号链接配置目录')
            for source in config_root.glob('*.json'):
                if source.is_symlink():
                    raise ValueError('拒绝备份符号链接配置')
                shutil.copyfile(source, stage / 'config' / source.name)
                (stage / 'config' / source.name).chmod(0o600)
            media_root = root / 'data' / 'alerts'
            if media_root.is_symlink():
                raise ValueError('拒绝备份符号链接证据目录')
            (stage / 'alerts').mkdir(mode=0o700)
            for source in media_root.iterdir():
                if MEDIA.fullmatch(source.name):
                    if source.is_symlink() or not source.is_file():
                        raise ValueError('拒绝备份非普通证据文件')
                    shutil.copyfile(source, stage / 'alerts' / source.name)
                    (stage / 'alerts' / source.name).chmod(0o600)
            audit = audit_evidence(stage / 'events.sqlite3', stage / 'alerts')
            files = {str(p.relative_to(stage)): {'bytes': p.stat().st_size, 'sha256': digest(p)}
                     for p in stage.rglob('*') if p.is_file()}
            manifest = {'version': 1, 'created_at': time.time(), 'consistent_offline': True,
                        'graph_included': graphs.exists(), 'files': files, 'evidence_audit': audit}
            (stage / 'manifest.json').write_text(json.dumps(manifest, ensure_ascii=False, indent=2))
            (stage / 'manifest.json').chmod(0o600)
            verify_backup(stage)
            stage.rename(target)
            return {'backup': str(target), 'files': len(files), 'graph_included': graphs.exists(),
                    'evidence_audit': audit['counts']}
        except BaseException:
            shutil.rmtree(stage)
            raise


def verify_backup(directory):
    root = Path(directory).resolve()
    if (root / 'manifest.json').is_symlink():
        raise ValueError('无效备份清单')
    manifest = json.loads((root / 'manifest.json').read_text())
    files = manifest.get('files', {})
    if manifest.get('version') != 1 or not isinstance(files, dict) or 'events.sqlite3' not in files:
        raise ValueError('无效备份清单')
    for name, expected in files.items():
        relative = Path(name)
        if relative.is_absolute() or '..' in relative.parts:
            raise ValueError('备份包含无效路径')
        path = root / relative
        if any(p.is_symlink() for p in [path, *path.parents] if p != root.parent):
            raise ValueError('备份包含符号链接')
        if not path.is_file() or path.stat().st_size != expected['bytes'] or digest(path) != expected['sha256']:
            raise ValueError('备份文件缺失或校验失败：' + name)
    for name in ('events.sqlite3', 'graph.sqlite3'):
        if name in files:
            with readonly(root / name) as db:
                if db.execute('PRAGMA integrity_check').fetchone()[0] != 'ok':
                    raise ValueError('备份数据库完整性检查失败')
    return manifest


def rehearse(directory):
    manifest = verify_backup(directory)
    with tempfile.TemporaryDirectory(prefix='monitor-restore-check-') as folder:
        target = Path(folder)
        (target / 'alerts').mkdir(mode=0o700)
        for name in manifest['files']:
            path = target / name
            path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            shutil.copyfile(Path(directory) / name, path)
            path.chmod(0o600)
        audit = audit_evidence(target / 'events.sqlite3', target / 'alerts', deep=True)
        return {'verified': True, 'restored_to_temporary_directory': True,
                'graph_included': manifest['graph_included'], 'evidence_audit': audit,
                'note': '验证哈希、SQLite、影像探测；未启动摄像头、模型或 Agent。原有证据缺失会在巡检中列出。'}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--root', type=Path, default=ROOT)
    parser.add_argument('--db', type=Path)
    sub = parser.add_subparsers(dest='command', required=True)
    audit = sub.add_parser('audit'); audit.add_argument('--deep', action='store_true')
    save = sub.add_parser('backup'); save.add_argument('--destination', type=Path)
    verify = sub.add_parser('verify'); verify.add_argument('directory', type=Path)
    restore = sub.add_parser('rehearse'); restore.add_argument('directory', type=Path)
    args = parser.parse_args()
    db = args.db or Path(os.environ.get('MONITOR_EVENT_DB', args.root / 'data' / 'monitor-events.sqlite3'))
    try:
        if args.command == 'audit':
            result = audit_evidence(db, args.root / 'data' / 'alerts', args.deep)
        elif args.command == 'backup':
            result = backup(args.root, db, args.destination or args.root / 'data' / 'maintenance-backups')
        elif args.command == 'rehearse':
            result = rehearse(args.directory)
        else:
            data = verify_backup(args.directory)
            result = {'verified': True, 'files': len(data['files']), 'graph_included': data['graph_included']}
        print(json.dumps(result, ensure_ascii=False, indent=2))
    except (OSError, ValueError, RuntimeError, sqlite3.Error) as exc:
        parser.exit(1, str(exc) + '\n')


if __name__ == '__main__':
    main()
