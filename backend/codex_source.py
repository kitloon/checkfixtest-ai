"""Bounded, read-only source operations for the Codex review protocol."""
import os
import re
import stat
import time
from contextlib import ExitStack
from pathlib import Path

from fastapi import HTTPException

from . import source_context
from .codex_reviews import CREDENTIAL_LINE, PRIVATE_KEY, sanitize


MAX_FILE_BYTES = 1024 * 1024
MAX_FILES = 20_000
MAX_SEARCH_BYTES = 32 * 1024 * 1024
MAX_QUERY_CHARS = 240
MAX_REQUESTS = 3
MAX_LINES = 45
MAX_RESULTS = 14
MAX_LINE_CHARS = 320
MAX_PATH_CHARS = 500
FULL_SUFFIXES = source_context.SOURCE_SUFFIXES | {
    '.md', '.mdx', '.rst', '.toml', '.yaml', '.yml', '.json', '.jsonc', '.json5', '.xml',
    '.sql', '.prisma', '.graphql', '.gql', '.proto', '.gradle', '.properties', '.ini',
    '.kts', '.sh', '.bash', '.zsh', '.tf', '.tsx', '.sass', '.less', '.hcl', '.csproj',
    '.fs', '.fsproj', '.sln', '.swiftinterface', '.hpp', '.cc', '.hh', '.cxx', '.m', '.mm',
    '.r', '.scala', '.ex', '.exs', '.erl', '.hrl', '.lua', '.clj', '.pl', '.pm', '.s', '.zig',
    '.jinja', '.jinja2', '.twig', '.ejs', '.hbs', '.astro',
}
FULL_FILENAME = {'makefile', 'dockerfile', 'gemfile', 'rakefile', 'podfile', 'cmakelists.txt',
                 'procfile', 'justfile', '.gitignore', '.dockerignore', '.editorconfig',
                 '.prettierrc', '.eslintrc', '.gitlab-ci.yml'}
FULL_EXCLUDED = (source_context.EXCLUDED - {'test', 'tests', '__tests__', 'fixtures'}) | {
    'uploads', 'backups', 'dumps', '__snapshots__', 'bower_components', 'obj', 'out', 'artifacts',
}
PUBLIC_HIDDEN = {name for name in FULL_FILENAME if name.startswith('.')} | {'.github', '.circleci', '.gitlab'}
PRIVATE_OR_GENERATED = re.compile(
    r'(?:^|[._-])(?:service[-_]?account|adminsdk|keystore|keychain|auth|passwd|passwords?|secrets?|tokens?|dump|backup)(?:[._-]|$)'
    r'|(?:^|/)(?:package-lock|npm-shrinkwrap|composer\.lock|pnpm-lock|yarn\.lock|local\.properties|google-services\.json)(?:$|\.)'
    r'|(?:^|\.)(?:lock|tsbuildinfo|map|tfstate)(?:\.|$)', re.I)
CREDENTIAL_URL = re.compile(r'(?i)\b([a-z][a-z\d+.-]*://)[^/\s"\'<>@]+@')


def skip_full_part(part):
    return ((part.startswith('.') and part.lower() not in PUBLIC_HIDDEN)
            or part.lower() in FULL_EXCLUDED or bool(source_context.PRIVATE_NAME.search(part)))


def full_private_file(path):
    # Authentication source code is eligible; authentication data/config is private.
    return (path.suffix.lower() not in source_context.SOURCE_SUFFIXES
            and bool(PRIVATE_OR_GENERATED.search(path.name)))


class SourceLookup:
    def __init__(self, root, access_mode, credentials):
        self.mode = access_mode
        self.credentials = credentials
        self.root = None
        self.names = []
        self.matches = set()
        self.limited = False
        self.identity = None
        if not root or access_mode not in {'full_project', 'read_only'}:
            return
        try:
            directory = source_context.source_folder(str(root))
            if str(directory) != str(root):
                return
            self.root = directory
            info = directory.stat()
            self.identity = info.st_dev, info.st_ino
            deadline = time.monotonic() + 5
            full = access_mode == 'full_project'
            skip = skip_full_part if full else source_context.excluded_part
            suffixes = FULL_SUFFIXES if full else source_context.SOURCE_SUFFIXES
            filenames = FULL_FILENAME if full else set()
            generated = r'\.(?:min|bundle|generated)\.' if full else r'\.(?:test|spec|min|bundle|generated)\.'
            scan_status = {}
            entries = source_context.source_names(directory, deadline, suffixes,
                FULL_EXCLUDED if full else source_context.EXCLUDED, filenames, skip, scan_status)
            for name in entries:
                if len(self.names) >= MAX_FILES or time.monotonic() >= deadline:
                    self.limited = True
                    break
                path = Path(name)
                if (len(name) <= MAX_PATH_CHARS and not path.is_absolute() and '..' not in path.parts
                        and not any(skip(p) for p in path.parts)
                        and (path.suffix.lower() in suffixes or path.name.lower() in filenames)
                        and not re.search(generated, path.name, re.I) and not (full and full_private_file(path))
                        and not (directory / name).is_symlink()):
                    self.names.append(name)
            self.names = sorted(set(self.names))
            self.limited = self.limited or bool(scan_status.get('truncated'))
        except (HTTPException, OSError, ValueError):
            self.root = None
            self.names = []

    def scope(self):
        if not self.root:
            return {'mode': 'no_source', 'indexed_files': 0}
        return {'mode': self.mode, 'indexed_files': len(self.names), 'index_limit_reached': self.limited,
                'scope': ('Search, list and read project code, authored tests, documentation, configuration and schemas.' if self.mode == 'full_project'
                          else 'Find files with a specific text or filename query, then read matching files.'),
                'limits': 'Git ignores apply in repositories. Dependencies, private files, generated data and symlinks are excluded. '
                          'Reads are limited to 1 MiB per file; inventory and searches have time and size limits.'}

    def _open_source(self, name, byte_budget=MAX_FILE_BYTES, *, binary=False):
        # Resolve each component under an open directory descriptor. A replaced directory,
        # symlink or FIFO must never redirect a source read or leave the worker blocked.
        limit = byte_budget if binary else min(byte_budget, MAX_FILE_BYTES)
        try:
            with ExitStack() as stack:
                def descriptor(path, flags, parent=None):
                    fd = os.open(path, flags | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent)
                    stack.callback(os.close, fd)
                    return fd
                directory = descriptor(self.root, os.O_DIRECTORY | os.O_RDONLY)
                info = os.fstat(directory)
                if (info.st_dev, info.st_ino) != self.identity:
                    return '', 0
                parts = Path(name).parts
                for part in parts[:-1]:
                    directory = descriptor(part, os.O_DIRECTORY | os.O_RDONLY, directory)
                fd = descriptor(parts[-1], os.O_RDONLY, directory)
                info = os.fstat(fd)
                if not stat.S_ISREG(info.st_mode) or info.st_size > limit:
                    return '', 0
                with os.fdopen(fd, 'rb', closefd=False) as stream:
                    raw = stream.read(limit + 1)
                if len(raw) > limit:
                    return '', len(raw)
                if binary:
                    return raw, len(raw)
                if b'\0' in raw:
                    return '', len(raw)
                return raw.decode('utf-8'), len(raw)
        except (OSError, ValueError, UnicodeError):
            return '', 0

    def _lines(self, text):
        def mask(match):
            return '\n'.join('[REDACTED]' for _ in range(match.group().count('\n') + 1))
        # Preserve original line numbers even when whole credential blocks are suppressed.
        text = CREDENTIAL_LINE.sub(mask, PRIVATE_KEY.sub(mask, text))
        text = CREDENTIAL_URL.sub(r'\1[REDACTED]@', text)
        return text.splitlines()

    def operation(self, request):
        if not self.root:
            return {'error': 'No source folder is available.'}
        if not isinstance(request, dict):
            return {'error': 'Invalid source request.'}
        op, query, path = (request.get(key, '') for key in ('op', 'query', 'path'))
        if (not isinstance(query, str) or len(query) > MAX_QUERY_CHARS or not isinstance(path, str)
                or len(path) > MAX_PATH_CHARS or Path(path).is_absolute() or '..' in Path(path).parts):
            return {'error': 'Use a project-relative path and a short literal query.'}
        path = str(Path(path)) if Path(path).parts else ''
        if op == 'read':
            if path not in self.names or (self.mode == 'read_only' and path not in self.matches):
                return {'error': 'File unavailable. Search the project for the specific filename or text first.'}
            start, end = request.get('start_line'), request.get('end_line')
            if type(start) is not int or type(end) is not int or not (1 <= start <= end):
                return {'error': 'Use a one-based inclusive line range.'}
            text, _ = self._open_source(path)
            if not text:
                return {'error': 'The file is empty, unreadable, or exceeds the size limit.'}
            lines = self._lines(text)
            last = min(end, start + MAX_LINES - 1, len(lines))
            return {'path': path, 'total_lines': len(lines), 'lines': [
                {'line': i, 'text': sanitize(lines[i-1], self.credentials)[:MAX_LINE_CHARS]}
                for i in range(start, last + 1)]}
        if op not in ('list', 'search'):
            return {'error': 'Supported operations are list, search and read.'}
        query = query.strip().casefold()
        if (op == 'search' or self.mode == 'read_only') and len(query) < 2:
            return {'error': 'Supply a specific literal text or filename query (at least two characters).'}
        offset = request.get('offset', 0)
        if type(offset) is not int or offset < 0:
            return {'error': 'Invalid search offset.'}
        candidates = [name for name in self.names if not path or name == path or name.startswith(path.rstrip('/') + '/')]
        if op == 'list':
            names = [name for name in candidates if query in name.casefold()]
            page = names[offset:offset + 40]
            self.matches.update(page)
            return {'files': page, 'next_offset': offset + len(page) if offset + len(page) < len(names) else None}
        matches = []
        budget = MAX_SEARCH_BYTES
        deadline = time.monotonic() + 4
        for index in range(offset, len(candidates)):
            if len(matches) >= MAX_RESULTS or budget < MAX_FILE_BYTES or time.monotonic() >= deadline:
                return {'matches': matches, 'next_offset': index}
            name = candidates[index]
            text, size = self._open_source(name, budget)
            budget -= size
            if query not in text.casefold():
                continue
            hits = []
            for i, line in enumerate(self._lines(text), 1):
                if query in line.casefold():
                    clean = sanitize(line, self.credentials)
                    if query not in clean.casefold():
                        continue
                    pos = max(0, clean.casefold().index(query) - 75)
                    hits.append({'path': name, 'line': i, 'text': clean[pos:pos + MAX_LINE_CHARS]})
                    if len(hits) >= 2:
                        break
            if hits:
                self.matches.add(name)
                matches.extend(hits)
        return {'matches': matches, 'next_offset': None}
