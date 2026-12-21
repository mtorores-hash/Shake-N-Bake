"""Atomic same-directory writes for durable recording metadata and artifacts."""
import json
import os
from pathlib import Path
from tempfile import NamedTemporaryFile

def atomic_json(path,value):
    path=Path(path);path.parent.mkdir(parents=True,exist_ok=True)
    temp=None
    try:
        with NamedTemporaryFile(mode='w',encoding='utf-8',dir=path.parent,prefix=path.name+'.',suffix='.tmp',delete=False) as file:
            temp=Path(file.name);json.dump(value,file,allow_nan=False,separators=(',',':'));file.flush();os.fsync(file.fileno())
        temp.replace(path)
    finally:
        if temp:temp.unlink(missing_ok=True)
