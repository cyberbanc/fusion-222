"""Private PAPER replay projection. Consumes a producer-owned read-only snapshot.
Only five required kinds; no external calls or connection creation.
The output is a projection, not a claimed full-history native export.
"""
import datetime as dt, hashlib, json, os, zipfile
from pathlib import Path
KINDS=('candle1','candle_tf','decision','snapshot','source')
PROFILES={'classic':'FUSION-R3-', 'trend':'FUSION-TREND-'}
def wire(row):
    return json.dumps(row,ensure_ascii=False,allow_nan=False,separators=(',',':')).encode()+b'\n'
def project(reader, producer, metadata, target):
    """reader.export_batches uses native producer ordering within one transaction."""
    if producer not in PROFILES or metadata['mode']!='PAPER' or not metadata['version'].startswith(PROFILES[producer]):
        raise ValueError('producer identity mismatch')
    ts=metadata['exported_ts']
    if type(ts) is not int or dt.datetime.fromisoformat(metadata['exported_utc']).timestamp()!=ts:
        raise ValueError('invalid cutoff')
    target=Path(target); partial=target.with_suffix('.part')
    if target.exists() or partial.exists(): raise FileExistsError(target)
    counts={}; hashes={}
    try:
        with zipfile.ZipFile(partial,'x',zipfile.ZIP_DEFLATED,compresslevel=5) as z:
            for kind in KINDS:
                name=kind+'.jsonl'; h=hashlib.sha256(); n=0
                with z.open(name,'w') as f:
                    for batch in reader.export_batches(kind):
                        for row in batch:
                            b=wire(row); f.write(b); h.update(b); n+=1
                counts[kind]=n; hashes[name]=h.hexdigest()
            m={**metadata,'counts':counts,'sha256_jsonl':hashes,'projection_scope':list(KINDS),'consistency':'Repeatable-read database snapshot; projected replay input, not full history export.'}
            z.writestr('manifest.json',json.dumps(m,ensure_ascii=False,indent=2))
        with zipfile.ZipFile(partial) as z:
            if z.testzip() is not None: raise ValueError('projection CRC failure')
            for kind in KINDS:
                name=kind+'.jsonl'; h=hashlib.sha256(); count=0
                with z.open(name) as f:
                    for line in f: h.update(line);count+=1
                if count!=counts[kind] or h.hexdigest()!=hashes[name]: raise ValueError('projection verification failed')
        os.replace(partial,target)
        return m
    except BaseException:
        if partial.exists(): partial.unlink()
        raise

"""Producer-side integration; deliberately not an HTTP route or a worker.
Call with the producer's existing Store in a scheduled private PAPER job.
No independent database credentials, new grants, public endpoint, or order APIs.
"""
import datetime as dt
import time

def export_replay_input(store,producer,config,target):
    if producer not in ('classic','trend'): raise ValueError('invalid producer')
    if config.get('mode','PAPER')!='PAPER': raise ValueError('not PAPER')
    # Match the deployed native exporter: sample clock before the snapshot,
    # then keep all five streams on one native repeatable-read transaction.
    ts=int(time.time())
    metadata={'mode':'PAPER','version':config['version'],'config':config,
              'exported_ts':ts,'exported_utc':dt.datetime.fromtimestamp(ts,dt.timezone.utc).isoformat()}
    with store.export_snapshot() as reader:
        return project(reader,producer,metadata,target)
