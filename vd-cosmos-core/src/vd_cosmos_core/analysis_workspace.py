"""ClineSR extension workspace setup and metadata-only canary inventory."""
from pathlib import Path
import os
import re
from stat import S_ISDIR, S_ISLNK, S_ISREG

from .errors import FlowError
from .files import atomic_write, digest, json_bytes


WORKSPACE_ENVIRONMENT_ERRORS = {'analysis_workspace_extra_skill', 'analysis_workspace_unavailable',
                                'analysis_workspace_path_unsafe'}


def shared_mode(config):
    return config.raw['analyzer'].get('workspace_mode', 'isolated') == 'shared'


def entry_type(mode):
    if S_ISDIR(mode):
        return 'directory'
    if S_ISREG(mode):
        return 'file'
    return 'symlink' if S_ISLNK(mode) else 'other'


def shared_inventory(config, build):
    work = config.data_root / 'tasks' / build
    try:
        skills = []
        for folder in sorted((work / '.cline/skills').iterdir()):
            if not S_ISDIR(folder.lstat().st_mode):
                continue
            metadata = []

            def walk_error(error):
                raise error

            for directory, subdirs, files in os.walk(folder, followlinks=False, onerror=walk_error):
                for name in sorted(subdirs + files):
                    path = Path(directory) / name
                    props = path.lstat()
                    metadata.append((path.relative_to(folder).as_posix(), entry_type(props.st_mode),
                                     props.st_size, props.st_mtime_ns))
            skills.append({'name': folder.name, 'file_count': sum(row[1] == 'file' for row in metadata),
                           'manifest_sha256': digest(json_bytes(sorted(metadata)))})
        top_level = [{'name': path.name, 'type': entry_type(path.lstat().st_mode)}
                     for path in sorted(work.iterdir()) if path.name != '.cline']
    except OSError:
        raise FlowError(4, 'analysis_workspace_unavailable') from None
    count = sum(skill['name'] != 'vd-fix-analyze' for skill in skills)
    return {'mode': 'shared', 'summary': f'shared workspace: {count} other skills present',
            'other_skill_count': count, 'skills': skills, 'top_level': top_level}


def shared_review_flags(config, inventory):
    patterns = config.raw['analyzer'].get('shared_workspace', {}).get('sensitive_skill_patterns', [])
    return [f"sensitive_skill_present:{skill['name']}" for skill in inventory['skills']
            if any(re.search(pattern, skill['name']) for pattern in patterns)]


def seal(path, directory):
    mode = path.lstat().st_mode
    if path.is_symlink() or (directory and not S_ISDIR(mode)) or (not directory and not S_ISREG(mode)):
        raise FlowError(4, 'analysis_workspace_skill_changed')
    if (mode & 0o777) != (0o555 if directory else 0o444):
        raise FlowError(4, 'analysis_workspace_skill_changed')


def inventory(root, marker):
    """Hash path, size, and mtime. Do not open any ordinary skill files."""
    if not root.is_dir() or root.is_symlink():
        return {'present': False, 'manifest_sha256': None}
    entries = []
    marker_seen = False
    for directory, subdirs, files in os.walk(root, followlinks=False):
        relative = Path(directory).relative_to(root)
        for name in sorted(subdirs + files):
            path = root / relative / name
            props = path.lstat()
            if path.is_symlink():
                continue
            entries.append(((relative / name).as_posix(), props.st_size, props.st_mtime_ns))
            marker_seen |= relative == Path('.') and name == marker and S_ISDIR(props.st_mode)
    return {'present': marker_seen, 'manifest_sha256': digest(json_bytes(sorted(entries)))}


def inspect_canaries(config):
    options = config.raw['analyzer'].get('cline_extension', {})
    audit = {'mode': '人工监督模式', 'isolation_verified': False, 'inventories': {}, 'config_digests': {}}
    for name in ('normal_skills', 'global_skills'):
        path = options.get(name)
        marker = options.get('canary')
        if path and marker and Path(marker).name == marker and marker not in {'.', '..'}:
            audit['inventories'][name] = inventory(config.source(path), marker)
    for scope, path in options.get('config_files', {}).items():
        target = config.source(path)
        if target.is_file() and not target.is_symlink():
            try:
                with target.open('rb') as stream:
                    data = stream.read(8 * 1024 * 1024 + 1)
                if len(data) <= 8 * 1024 * 1024:
                    audit['config_digests'][scope] = digest(data)
            except OSError:
                audit['config_digests'][scope] = None
    return audit


def validate_skill(config, build, expected):
    work = config.data_root / 'tasks' / build
    cline = work / '.cline'
    skills = cline / 'skills'
    folder = skills / 'vd-fix-analyze'
    path = folder / 'SKILL.md'
    if any(p.is_symlink() for p in (work, cline, skills)) or skills.resolve() != skills:
        raise FlowError(4, 'analysis_workspace_path_unsafe')
    try:
        seal(folder, True)
        seal(path, False)
        if not shared_mode(config) and (
                {p.name for p in cline.iterdir()} != {'skills'} or {p.name for p in skills.iterdir()} != {folder.name}):
            raise FlowError(4, 'analysis_workspace_extra_skill')
        if {p.name for p in folder.iterdir()} != {'SKILL.md'} or digest(path.read_bytes()) != expected:
            raise FlowError(4, 'analysis_workspace_skill_changed')
    except OSError:
        raise FlowError(4, 'analysis_workspace_unavailable') from None


def setup_workspace(config, build, raw):
    work = config.data_root / 'tasks' / build
    cline = work / '.cline'
    folder = cline / 'skills' / 'vd-fix-analyze'
    path = folder / 'SKILL.md'
    identity = digest(raw)
    skills = folder.parent
    if any(p.is_symlink() for p in (work, cline, skills)) or skills.resolve() != skills:
        raise FlowError(4, 'analysis_workspace_path_unsafe')
    if not cline.exists() or (shared_mode(config) and not folder.exists() and not folder.is_symlink()):
        atomic_write(config.data_root, path, raw)
        path.chmod(0o444)
        folder.chmod(0o555)
    validate_skill(config, build, identity)
    audit = shared_inventory(config, build) if shared_mode(config) else inspect_canaries(config)
    return {'path': str(path), 'sha256': identity, 'audit': audit}
