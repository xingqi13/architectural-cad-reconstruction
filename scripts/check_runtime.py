# Read-only dependency and CAD discovery. No commands are started.
import importlib.util
import json
import os
from pathlib import Path
import shutil
import sys

def main():
    modules = {n: importlib.util.find_spec(n) is not None for n in ('ezdxf','shapely','pymupdf','fitz','matplotlib')}
    found = set()
    for exe in ('accoreconsole.exe','acad.exe'):
        entry = shutil.which(exe)
        if entry:
            found.add(str(Path(entry).resolve()))
        for key in ('ProgramFiles','ProgramW6432'):
            if os.getenv(key):
                try:
                    for file in (Path(os.environ[key]) / 'Autodesk').glob('AutoCAD */' + exe):
                        if file.is_file():
                            found.add(str(file))
                except OSError:
                    continue
    print(json.dumps(dict(python=sys.executable, module_candidates=modules, cad_candidates=sorted(found),
                          native_reopen_verified=False), ensure_ascii=False))

if __name__ == '__main__':
    main()
