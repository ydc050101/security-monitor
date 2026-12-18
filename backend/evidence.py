"""Read-only presence checks for canonical event media; never trust payload paths."""
from pathlib import Path
import re

DEFAULT_EVIDENCE_DIR = Path(__file__).resolve().parents[1] / 'data' / 'alerts'


def media_presence(event, directory=DEFAULT_EVIDENCE_DIR):
    eid=event['id'];root=Path(directory)
    def exists(suffix, referenced):
        if not referenced or not re.fullmatch(r'[0-9a-f]{12}',eid):return False
        path=root/f'{eid}{suffix}'
        try:return not path.is_symlink() and path.is_file() and path.stat().st_size>0
        except OSError:return False
    snapshot=exists('.jpg',event.get('snapshot'))
    video=exists('.mp4',event.get('video') if event.get('video_status')=='ready' else '')
    return {'snapshot':snapshot,'video':video,'available':snapshot or video,
            'reason':None if snapshot or video else 'expired' if event.get('video_status')=='expired'
                     else 'file_missing' if event.get('snapshot') or event.get('video') else 'not_recorded'}
