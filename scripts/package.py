"""Create a portable source release without credentials, data, caches, or Git."""
from pathlib import Path
import tarfile
import zipfile

ROOT = Path(__file__).resolve().parents[1]
FILES = ['.gitignore', '.gitattributes', '.python-version', '.dockerignore', 'pyproject.toml', 'uv.lock',
         'requirements.txt', 'README.md', 'start.sh', 'start.ps1', 'Start Windows.cmd',
         'open-linux-dashboard.ps1', 'Open Linux Dashboard.cmd']
DIRS = ['engine', 'tests', 'scripts', 'docs', 'deploy', '.github', 'dashboard/dist', 'dashboard/.openai']
paths = [ROOT / name for name in FILES if (ROOT / name).is_file()]
for directory in DIRS:
    paths += [p for p in (ROOT / directory).rglob('*') if p.is_file() and '__pycache__' not in p.parts and p.suffix != '.pyc']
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
