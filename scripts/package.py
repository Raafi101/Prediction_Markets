"""Create a portable source release without credentials, data, caches, or Git."""
from pathlib import Path
import tarfile
import zipfile

ROOT = Path(__file__).resolve().parents[1]
FILES = ['.gitignore', '.gitattributes', '.python-version', '.dockerignore', 'pyproject.toml', 'uv.lock',
         'requirements.txt', 'README.md', 'start.sh', 'start.ps1', 'Start Windows.cmd',
         'open-linux-dashboard.ps1', 'Open Linux Dashboard.cmd']
DIRS = ['engine', 'tests', 'scripts', 'docs', 'deploy', '.github', 'dashboard/dist']
PRIVATE_DIRS = {'.git', '.ssh', '.openai', '__pycache__', 'data', 'run-logs'}
PRIVATE_SUFFIXES = {'.pyc', '.pem', '.key', '.p12', '.pfx', '.token', '.sqlite', '.sqlite3', '.parquet', '.log'}
PRIVATE_NAMES = {'keys.txt', 'id_rsa', 'id_ecdsa', 'id_ed25519', 'id_dsa'}


def include(path):
    relative = path.relative_to(ROOT)
    name = path.name.lower()
    return (
        path.is_file()
        and not path.is_symlink()
        and not PRIVATE_DIRS.intersection(part.lower() for part in relative.parts)
        and name not in PRIVATE_NAMES
        and not name.startswith('.env')
        and '.sqlite' not in name
        and path.suffix.lower() not in PRIVATE_SUFFIXES
    )


paths = [ROOT / name for name in FILES if include(ROOT / name)]
for directory in DIRS:
    paths += [p for p in (ROOT / directory).rglob('*') if include(p)]
out = ROOT / 'artifacts'
out.mkdir(exist_ok=True)
with zipfile.ZipFile(out / 'Prediction_Markets-source.zip', 'w', zipfile.ZIP_DEFLATED, compresslevel=9) as archive:
    for path in sorted(paths):
        archive.write(path, 'Prediction_Markets/' + path.relative_to(ROOT).as_posix())
with tarfile.open(out / 'Prediction_Markets-source.tar.gz', 'w:gz') as archive:
    for path in sorted(paths):
        name = 'Prediction_Markets/' + path.relative_to(ROOT).as_posix()
        info = archive.gettarinfo(path, arcname=name)
        info.mode = 0o755 if path.suffix == '.sh' else 0o644
        info.uid = info.gid = 0
        info.uname = info.gname = ''
        with path.open('rb') as handle:
            archive.addfile(info, handle)
print(f'Packaged {len(paths)} source files; credentials and trading data excluded.')
