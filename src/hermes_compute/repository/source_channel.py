"""Full project access. Transfer file manifests in pages and source bytes only on a cache miss."""
from contextlib import nullcontext
import json

from hermes_compute.agents import project_agent
from hermes_compute.projects import project_space as space
from hermes_compute.repository import repo_policy
from hermes_compute.repository import source_git
from hermes_compute.repository import source_tree as tree
from hermes_compute.network.routes import ID, SHA, require
from hermes_compute.common.wire import send, packet, digest, worker_reply


def pages(writer, kind, rows):
    for i in range(0,len(rows),256):
        send(writer,kind=kind,items=rows[i:i+256])
    send(writer,kind=kind,items=[])


def receive(reader, kind, count):
    items=[]
    while True:
        msg=worker_reply(reader) if kind=='want' else packet(reader)
        require(msg.get('kind')==kind and type(msg.get('items')) is list and len(msg['items'])<=256,'invalid page')
        if not msg['items']:
            return items
        items.extend(msg['items'])
        require(len(items)<=count,'unexpected page count')


def read_exact(reader, size):
    require(type(size) is int and 0<=size<=tree.FILE_BYTES,'file size')
    raw=bytearray()
    while len(raw)<size:
        chunk=reader.read(min(size-len(raw),65536))
        if not chunk:
            raise EOFError('incomplete source')
        raw.extend(chunk)
    return bytes(raw)


def requested(job):
    mode=job.get('workspace','auto')
    task=job['task'].casefold()
    if mode=='auto' and (repo_policy.READ_ONLY.search(task) or any(t in task for t in (
            'без правок', 'без изменений', 'только чтение', 'read-only', 'do not edit'))):
        return 'server'
    return mode


def run_worker(reader, writer, req, settings, endpoint, base, check):
    from hermes_compute.controller import model_task
    name=req['project']; scope=settings['source_trees'][name]
    require(set(req)=={'op','owner','attempt','project','model','snapshot','scope','size','count','workspace'}
            and ID.fullmatch(req['attempt']) and SHA.fullmatch(req['snapshot']) and req['model']==endpoint['model']
            and req['scope']==tree.signature(scope) and name in settings['projects'] and req['workspace'] in ('auto','server','local')
            and type(req['size']) is int and req['size']>=0 and type(req['count']) is int and req['count']>0,'unapproved source tree')
    policy=tree.validate(scope['policy'])
    stamp=dict(attempt=req['attempt'],snapshot=req['snapshot'])
    source_git.expire(base,settings['source_trees'],repo_policy.budget(settings,base)['ttl'])
    budget=repo_policy.budget(settings,base)
    room=repo_policy.capacity(budget)
    # Cold: worktree, Git objects and a new pack. Warm: import the actual pack,
    # allow for new objects, and check any replacement pack separately before writing.
    pack_reserve=req['size']
    if req['workspace']!='server':
        with space._directory(base/'Cache') as folder:
            _,_,meta,pack=source_git._cached(folder,name,budget['quota'])
            if meta.get('scope')==req['scope']:
                pack_reserve=len(pack)
            del meta,pack
    peak=2*req['size'] + pack_reserve + req['count']*2048
    ready=peak<=room and req['count']*4+128<space.QUOTA_ENTRIES and req['size']>0
    if ready and req['workspace']!='server':
        try:
            source_git.executable(settings)
        except (ValueError,OSError,KeyError):
            ready=False
    if req['workspace']=='local' and not ready:
        send(writer,kind='source-denied',**stamp)
        return None
    mode='local' if ready and req['workspace']!='server' else 'server'
    send(writer,kind='source-ready',mode=mode,**stamp)
    if mode=='local':
        pairs=receive(reader,'index',req['count'])
        hashes=dict(pairs)
        require(len(hashes)==len(pairs)==req['count'] and tree.signature(hashes)==req['snapshot']
                and set(settings['projects'][name]+scope['reference'])<=hashes.keys()
                and all(tree.allowed(policy,n) and SHA.fullmatch(h) for n,h in hashes.items()),'unapproved file')
        workspace=source_git.Mirror(base,settings,name,req['attempt'],hashes,req['scope'])
    else:
        hashes={}
        workspace=nullcontext(None)
    with workspace as mirror:
        need=mirror.need if mirror else []
        pages(writer,'want',need)
        size=0
        for path in need:
            assert mirror is not None
            frame=packet(reader,bound=8192)
            require(frame['path']==path and frame['kind']=='source-file','wrong input')
            raw=read_exact(reader,frame['size'])
            size+=len(raw)
            require(size<=req['size'],'transfer exceeded estimate')
            mirror.put(path,raw)
        git=mirror.finish() if mirror else None
        if mirror:
            require(sum((mirror.work/n).stat().st_size for n in hashes)==req['size'],'wrong source size')
            repo_policy.capacity(repo_policy.budget(settings,base))
        payload=packet(reader)
        require(set(payload)=={'attempt','brief','task'} and payload['attempt']==req['attempt']
                and payload['brief']['task']==payload['task'],'wrong task')
        model_task.check_task(payload['task'])
        check()
        work=mirror.work if mirror else base/'Workspaces'
        editable=hashes.keys()-set(scope['reference'])
        brief=dict(payload['brief'],source_mode=mode)
        report=project_agent.run(settings,base,work,hashes,req['attempt'],payload['task'],endpoint,
                                 repository=(brief,editable,reader,writer))
        operations=report.pop('operations',{})
        require(type(operations) is dict and len(json.dumps(operations,ensure_ascii=False).encode())<=98304,'edit limit')
        changed={}
        if mirror:
            for path in operations:
                require(path in editable,'read-only file')
                changed[path]=digest(tree.read(work,path))
        report.update(mode=mode,git=git,edits=operations,postimages=changed)
    require(not any((base/'Workspaces').iterdir()),'local workspace not clean')
    return report,payload


def controller(writer,reader,guard,view,rule,job,index,dev,stamp):
    from hermes_compute.repository import repo_context
    from hermes_compute.projects import project_wire as wire
    index.verify(job)
    require(set(rule['include'])<=index.keys(),'missing required inputs')
    selected=requested(job)
    scope=dict(policy=rule['source_tree'],reference=rule.get('reference',[]))
    guard()
    send(writer,op='source-agent',owner=dev['owner'],project=job['project'],model=job['grant'][2],
         scope=tree.signature(scope),size=index.size,count=len(index.hashes),workspace=selected,**stamp)
    ready=worker_reply(reader,bound=4096)
    if ready==dict(kind='source-denied',**stamp):
        raise LocalUnavailable('insufficient local budget or missing Git')
    mode=ready['mode']
    require(ready==dict(kind='source-ready',mode=mode,**stamp) and mode in ('server','local')
            and selected in ('auto',mode),'wrong workspace')
    if mode=='local':
        pages(writer,'index',list(index.hashes.items()))
    want=receive(reader,'want',len(index.hashes) if mode=='local' else 0)
    require(sorted(set(want))==want and set(want)<=index.keys(),'outside source tree')
    guard()
    for name in want:
        raw=tree.read(view,name)
        require(digest(raw)==index.hashes[name],'changed copy')
        send(writer,kind='source-file',path=name,size=len(raw))
        for start in range(0,len(raw),65536):
            data=raw[start:start+65536]
            require(writer.write(data)==len(data),'short source write')
        writer.flush()
    local=index.keys() if mode=='local' else set()
    expanded=dict(rule,include=sorted(index.editable))
    rpc=repo_context.Context(view,expanded,dict(job,references={n:index.hashes[n] for n in index.refs}),local)
    rpc.browser=tree.Browser(view,index.hashes,index.editable)
    guard()
    brief=dict(rpc.brief(),focus=job.get('focus',[]),files=len(index.hashes),roots=rule['source_tree']['roots'])
    send(writer,attempt=stamp['attempt'],task=job['task'],brief=brief)
    receipt=rpc.receive(reader,writer,guard,stamp['attempt'])
    report=receipt['report']
    require(receipt.get('digest')==wire.signature(report) and report['attempt']==stamp['attempt']
            and report['snapshot']==stamp['snapshot'] and report['model']==job['grant'][2]
            and report['task']==digest(job['task'].encode()) and report['mode']==mode,'source receipt mismatch')
    git=report['git']
    if mode=='local':
        require(git['files']==len(index.hashes) and git['branch']=='compute/'+stamp['attempt'] and git['changed']==len(want)
                and git['bytes']==sum(index.sizes[n] for n in want) and len(git['tree'])==40,'invalid local Git proof')
    else:
        require(git is None,'unexpected Git workspace')
    guard()
    updates=tree.replay(index,report['edits'])
    require(set(updates)==set(report['edits']),'empty edit')
    if mode=='local':
        require(report['postimages']=={n:digest(raw)for n,raw in updates.items()},'local edit mismatch')
        if updates:
            with space._directory(view,source=True) as folder,space._batch(folder,folder) as batch:
                for name,raw in updates.items():
                    parts=space._paths([name],source_tree=True)[name]
                    old=space._existing(folder,parts,tree.FILE_BYTES)
                    require(old and digest(old[0])==index.hashes[name],'copy no longer matches')
                    batch.update(parts,old,raw)
    require(all(tree.read(view,n)==raw for n,raw in updates.items()),'unverified changes')
    return receipt,want,dict(mode=mode,reason='complete_source_tree',source_count=len(index.hashes),source_bytes=index.size,
                             branch='compute/'+stamp['attempt'],base_commit=index.revision,git=git,
                             paths=job.get('focus',[]),queries=rpc.records,query_bytes=rpc.sent)


class LocalUnavailable(ValueError):
    """Explicit pre-launch refusal. Not a lost model response."""
