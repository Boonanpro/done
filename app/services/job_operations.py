"""Owner-visible call work. Never persist shell arguments, tool results or reasoning."""
import logging
import re
import shlex
from datetime import datetime
from pathlib import Path

from app.services import command_job_state as state

log = logging.getLogger(__name__)
SAFE = re.compile(r'[a-zA-Z0-9_@.-]{1,72}')
SKILL = re.compile(r'(?:^|/)([\w.-]{1,80})/SKILL\.md$')


def _file(value):
    name = Path(str(value)).name
    return name if SAFE.fullmatch(name) and not name.startswith('.') else ''


def _commands(command):
    """Only simple executables and script names. No options, inline code, stdin or arguments."""
    for line in command.splitlines()[:12]:
        if '<<' in line:
            line = line.split('<<', 1)[0]
            stop = True
        else:
            stop = False
        lexer = shlex.shlex(line, posix=True, punctuation_chars=';&|')
        lexer.whitespace_split = True
        part = []
        for token in [*lexer, ';']:
            if token in (';', '&&', '||', '|', '&'):
                if part:
                    yield part
                part = []
            else:
                part.append(token)
        if stop:
            break


def describe(name, args):
    programs, skills, targets = [], [], []
    if name in ('bash', 'commandExecution', 'exec_command'):
        command = str(args.get('command') or args.get('cmd') or '')[:8192]
        try:
            parts = list(_commands(command))
            if len(parts)==1 and _file(parts[0][0]) in ('zsh','bash','sh') and len(parts[0])==3 and parts[0][1] in ('-lc','-c'):
                parts = list(_commands(parts[0][2]))
            for part in parts[:16]:
                exe = _file(part[0])
                if not exe or exe in ('cd','export','echo','printf'):
                    continue
                script = ''
                if exe in ('python','python3','node','ruby','sh','bash','zsh') and len(part)>1:
                    if not part[1].startswith('-') and part[1].endswith(('.py','.mjs','.js','.sh','.ts','.rb')):
                        script = _file(part[1])
                programs.append((exe+' '+script).strip())
                if exe in ('cat','head','tail','sed','less','more','rg','grep','awk','bat','wc'):
                    for arg in part[1:]:
                        if SKILL.search(arg):
                            skills.append('/'.join(arg.split('/')[-3:]))
                        elif arg.endswith(('.py','.ts','.tsx','.md','.js')):
                            targets.append(_file(arg))
        except ValueError:
            pass
    elif name in ('read_file','edit_file','write_file','imageView'):
        path = str(args.get('path') or args.get('file_path') or '')
        if name=='read_file' and SKILL.search(path):
            skills.append('/'.join(path.split('/')[-3:]))
        else:
            targets.append(_file(path))
    elif name == 'check_skill':
        skill = str(args.get('skill_name') or args.get('name') or '')
        if SAFE.fullmatch(skill):
            skills.append(skill+'/SKILL.md')
    elif name == 'fileChange':
        targets.extend(_file(ch.get('path')) for ch in args.get('changes',[])[:10])
    elif name in ('webSearch','web_search'):
        action = args.get('action') or {}
        query = str(args.get('query') or (action.get('query') if isinstance(action,dict) else '') or '')
        if query and not re.search(r'(?i)token|password|secret|key|認証|暗証|パスワード|[=@:/]|[\w-]{24,}',query):
            targets.append(query[:90])
    elif name in ('browser','browser_plan','browser_flow','lookup','phone'):
        action = str(args.get('action') or args.get('source') or '')
        if SAFE.fullmatch(action):
            targets.append(action)
    return {k:list(dict.fromkeys(filter(None,v)))[:12] for k,v in (
        ('programs',programs),('skills',skills),('targets',targets)) if any(v)}


def observe(s, key, name, args, *, source, status='running', ms=None):
    """Keep one interval per invocation separately from progress consumed by the speech relay."""
    if not s.get('from_call'):
        return
    try:
        ops = s.setdefault('operations', [])
        entry = next((o for o in reversed(ops) if o['id']==key), None)
        now = state.now()
        details = describe(name,args)
        started = entry is not None
        if entry is None:
            entry = dict(id=key, name=name, source=source, at=now)
            ops.append(entry)
            if len(ops)>1000:
                del ops[0]
                s['operations_truncated'] = True
        entry.update(details)
        if status != 'running':
            elapsed = (datetime.fromisoformat(now)-datetime.fromisoformat(entry['at'])).total_seconds()
            entry.update(end=now, status=status)
            if started or isinstance(ms,(int,float)):
                entry['ms'] = max(0,round(ms if isinstance(ms,(float,int)) else elapsed*1000))
            if not started:
                entry['end_only'] = True
        else:
            entry.setdefault('status','running')
    except Exception:
        log.warning('Could not summarize job operation', exc_info=False)


def codex_item(job_id, turn, method, item):
    kind = item.get('type')
    if kind not in ('commandExecution','webSearch','fileChange','imageView','dynamicToolCall','mcpToolCall') or not item.get('id'):
        return
    # dan_job records directly at the tool, even if the caller times out.
    if kind=='mcpToolCall' and item.get('server')=='dan_job' and item.get('tool') not in ('browser_script','job_progress','job_confirmation'):
        return
    name = item.get('tool') or kind
    args = item.get('arguments') if 'tool' in item else item
    failed = item.get('status') in ('failed','declined','cancelled') or item.get('exitCode') not in (None,0) or item.get('success') is False
    status = 'running' if method=='item/started' else ('failed' if failed else 'finished')
    try:
        state.change(job_id, lambda s: observe(s, f"{turn}/{item['id']}",name,args or {},
                     source='Codex',status=status,ms=item.get('durationMs')))
    except Exception:
        log.warning('Could not save job operation')
