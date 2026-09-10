"""Render the service and refuse a competing known legacy trader."""
from pathlib import Path
import sys

root = Path(sys.argv[1]).resolve()
run_user = sys.argv[2]
if any(c in str(root) + run_user for c in '\n\r%"'):
    raise SystemExit("Unsupported service path/user characters")
for process in Path('/proc').glob('[0-9]*/cmdline'):
    try:
        command = process.read_bytes().replace(b'\x00', b' ').decode(errors='replace')
        cwd = (process.parent / 'cwd').resolve()
        legacy_cwd = cwd in {root / 'Prediction_Markets_ETH', root / 'Prediction_Markets_BTC'}
        if (legacy_cwd and 'src/app.js' in command) or any(str(root / old) in command for old in ('Prediction_Markets_ETH/src/app.js', 'Prediction_Markets_BTC/src/app.js')):
            raise SystemExit('A legacy trader is running. Stop its service before installing this engine.')
    except (PermissionError, FileNotFoundError, ProcessLookupError):
        pass
text = (root / 'deploy/eth-hourly.service').read_text()
text = text.replace('__PROJECT_DIR__', str(root)).replace('__RUN_USER__', run_user)
(root / 'data/eth-hourly.service').write_text(text)
