"""Install pinned official llama.cpp vision weights, atomically and with SHA256."""
import concurrent.futures
import hashlib
import json
from pathlib import Path
import urllib.request

REPO = 'ggml-org/SmolVLM-500M-Instruct-GGUF'
REVISION = '72e986006ef53e37cdd3f6d4241c90b0f01df376'
FILES = [
    ('SmolVLM-500M-Instruct-Q8_0.gguf', 436806912, '9d4612de6a42214499e301494a3ecc2be0abdd9de44e663bda63f1152fad1bf4'),
    ('mmproj-SmolVLM-500M-Instruct-Q8_0.gguf', 108783360, 'd1eb8b6b23979205fdf63703ed10f788131a3f812c7b1f72e0119d5d81295150'),
]


def install(root, item):
    name, size, digest = item
    target = root / name
    if target.exists():
        with target.open('rb') as handle:
            if target.stat().st_size == size and hashlib.file_digest(handle, 'sha256').hexdigest() == digest:
                return {'file': name, 'size': size, 'sha256': digest}
    partial = target.with_suffix('.download')
    request = urllib.request.Request(f'https://huggingface.co/{REPO}/resolve/{REVISION}/{name}?download=true')
    with urllib.request.urlopen(request, timeout=60) as response, partial.open('wb') as handle:
        while chunk := response.read(1024 * 1024):
            handle.write(chunk)
    with partial.open('rb') as handle:
        if partial.stat().st_size != size or hashlib.file_digest(handle, 'sha256').hexdigest() != digest:
            raise ValueError(f'{name}: size or SHA256 mismatch; kept incomplete file for inspection')
    partial.replace(target)
    print(f'{name}: SHA256 verified', flush=True)
    return {'file': name, 'size': size, 'sha256': digest}


if __name__ == '__main__':
    root = Path(__file__).resolve().parents[1] / 'models/vision'
    root.mkdir(parents=True, exist_ok=True)
    with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
        files = list(pool.map(lambda item: install(root, item), FILES))
    (root / 'manifest.json').write_text(json.dumps({'repo': REPO, 'revision': REVISION, 'files': files}, indent=2) + '\n')
