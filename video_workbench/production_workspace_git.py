"""Append immutable formal-video versions to a shared Git repository."""

import os
import re
import shlex
import subprocess
from pathlib import Path
from tempfile import TemporaryDirectory

from agent_service.contracts import ServiceError


_REF = 'refs/heads/main'
_SEGMENT = re.compile(r'[A-Za-z0-9][A-Za-z0-9_.-]{0,179}\Z')
_COMMIT = re.compile(rb'[0-9a-f]{40}\Z')


def worktree_path(path):
    parts = path.split('/')
    if not all(_SEGMENT.fullmatch(part) and part not in {'.', '..'} for part in parts):
        raise ServiceError('production_workspace_path_invalid', 422)
    return path


class WorkspaceGit:
    def __init__(self, remote, *, ssh_key=None, known_hosts=None):
        self.remote = str(remote)
        self.ssh_key = ssh_key
        self.known_hosts = known_hosts
        self.environment = dict(os.environ, GIT_TERMINAL_PROMPT='0',
                                GIT_AUTHOR_NAME='Video Service', GIT_AUTHOR_EMAIL='video-service@users.noreply.github.com',
                                GIT_COMMITTER_NAME='Video Service', GIT_COMMITTER_EMAIL='video-service@users.noreply.github.com')
        for name in ('GIT_DIR', 'GIT_WORK_TREE', 'GIT_INDEX_FILE', 'GIT_COMMON_DIR'):
            self.environment.pop(name, None)

    def _initialize(self, root):
        if self.ssh_key is not None:
            path = Path(root) / 'workspace-ssh-key'
            with os.fdopen(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), 'wb') as output:
                output.write(Path(self.ssh_key).read_bytes())
        self._git(root, 'init', '--bare')

    def _git(self, cwd, *args, data=None, allowed=(0,)):
        environment = self.environment
        if self.ssh_key is not None:
            command = shlex.join(['ssh', '-F', '/dev/null', '-o', 'BatchMode=yes',
                '-o', 'IdentitiesOnly=yes', '-o', 'StrictHostKeyChecking=yes',
                '-o', 'UserKnownHostsFile=' + self.known_hosts, '-i', str(Path(cwd) / 'workspace-ssh-key')])
            environment = dict(environment, GIT_SSH_COMMAND=command)
        try:
            result = subprocess.run(['git', '-c', 'core.hooksPath=.git-disabled-hooks', *args],
                cwd=cwd, env=environment, input=data, capture_output=True, timeout=60, check=False)
        except (OSError, subprocess.TimeoutExpired):
            raise ServiceError('production_workspace_git_unavailable', 503) from None
        if result.returncode not in allowed:
            raise ServiceError('production_workspace_git_failed', 503)
        return result

    def _head(self, root):
        result = self._git(root, 'ls-remote', '--exit-code', '--', self.remote, _REF, allowed=(0, 2))
        if result.returncode == 2:
            return None
        self._git(root, 'fetch', '--no-tags', '--', self.remote, _REF)
        return self._git(root, 'rev-parse', 'FETCH_HEAD').stdout.strip().decode('ascii')

    def _tree(self, root, commit, path):
        output = self._git(root, 'ls-tree', '-r', '-z', commit, '--', path + '/').stdout
        entries = {}
        for row in output.split(b'\0'):
            if not row:
                continue
            metadata, name = row.split(b'\t', 1)
            mode, kind, identity = metadata.split()
            if mode != b'100644' or kind != b'blob':
                raise ServiceError('production_workspace_remote_path_conflict', 409)
            entries[name.decode('utf-8')] = identity
        return entries

    def publish(self, path, files):
        prefix = worktree_path(path)
        if prefix.startswith('art/'):
            if 'manifest.json' not in files:
                raise ServiceError('production_workspace_path_invalid', 422)
        elif not prefix.startswith('projects/') or 'workspace.json' not in files:
            raise ServiceError('production_workspace_path_invalid', 422)
        with TemporaryDirectory(prefix='video-workspace-') as root:
            self._initialize(root)
            entries = {
                prefix + '/' + worktree_path(name):
                    self._git(root, 'hash-object', '-w', '--stdin', data=data).stdout.strip()
                for name, data in files.items()
            }
            # A self-drawn character gets one private namespace per approved
            # candidate. Retrying its publication must recover the first commit,
            # even after another project has advanced the workspace branch.
            immutable = (not prefix.startswith('art/') or
                         re.fullmatch(r'art/canvas-author-[a-f0-9]{32}', prefix) is not None)
            return self._publish_entries(root, prefix, entries, immutable=immutable)

    def _publish_entries(self, root, prefix, entries, *, immutable):
        for _ in range(3):
            head = self._head(root)
            existing = self._tree(root, head, prefix) if head else {}
            if existing:
                if immutable:
                    if existing != entries:
                        raise ServiceError('production_workspace_remote_version_conflict', 409)
                    marker = '/manifest.json' if prefix.startswith('art/') else '/workspace.json'
                    history = self._git(root, 'log', '-1', '--format=%H', '--diff-filter=A',
                                        head, '--', prefix + marker).stdout.strip()
                    if not _COMMIT.fullmatch(history) or self._tree(root, history.decode(), prefix) != entries:
                        raise ServiceError('production_workspace_remote_version_conflict', 409)
                    return history.decode()
                if all(existing.get(name) == identity for name, identity in entries.items()):
                    return head
            elif immutable and head and prefix.startswith('art/') and self._git(
                    root, 'log', '-1', '--format=%H', head, '--', prefix + '/').stdout.strip():
                # A withdrawn character must not reappear after a stale retry.
                raise ServiceError('production_workspace_remote_version_conflict', 409)
            elif head and self._git(root, 'cat-file', '-e', f'{head}:{prefix}',
                    allowed=(0, 128)).returncode == 0:
                raise ServiceError('production_workspace_remote_path_conflict', 409)
            self._git(root, 'read-tree', head) if head else self._git(root, 'read-tree', '--empty')
            index = b''.join(b'100644 ' + identity + b'\t' + name.encode() + b'\0'
                             for name, identity in sorted(entries.items()))
            self._git(root, 'update-index', '-z', '--index-info', data=index)
            tree = self._git(root, 'write-tree').stdout.strip().decode()
            parent = ['-p', head] if head else []
            commit = self._git(root, 'commit-tree', tree, *parent, '-m', 'Record ' + prefix).stdout.strip().decode()
            result = self._git(root, 'push', '--porcelain', '--', self.remote, f'{commit}:{_REF}', allowed=(0, 1, 128))
            if result.returncode == 0:
                return commit
            # A concurrent fast-forward or lost response is reconciled against
            # the new remote head before another non-forced push.
            if self._head(root) == head:
                raise ServiceError('production_workspace_git_failed', 503)
        raise ServiceError('production_workspace_git_busy', 503)

    def read_files(self, commit, path):
        if not _COMMIT.fullmatch(commit.encode('ascii', errors='replace')):
            raise ServiceError('production_workspace_commit_invalid', 422)
        prefix = worktree_path(path)
        with TemporaryDirectory(prefix='video-workspace-') as root:
            self._initialize(root)
            head = self._head(root)
            if head is None or self._git(root, 'merge-base', '--is-ancestor', commit, head, allowed=(0, 1, 128)).returncode:
                raise ServiceError('production_workspace_commit_missing', 404)
            entries = self._tree(root, commit, prefix)
            return {
                name[len(prefix) + 1:]: self._git(root, 'cat-file', 'blob', identity.decode()).stdout
                for name, identity in entries.items()
            }

    def read_shot_edit(self, base, candidate, path, source_path, expected_files):
        if any(type(value) is not str or not _COMMIT.fullmatch(value.encode('ascii', errors='replace'))
               for value in (base, candidate)):
            raise ServiceError('production_workspace_commit_invalid', 422)
        prefix = worktree_path(path)
        source = prefix + '/' + worktree_path(source_path)
        if not source_path.startswith('project/modules/') or source_path not in expected_files:
            raise ServiceError('production_workspace_path_invalid', 422)
        with TemporaryDirectory(prefix='video-workspace-') as root:
            self._initialize(root)
            head = self._head(root)
            if head is None or self._git(root, 'merge-base', '--is-ancestor', base, head, allowed=(0, 1, 128)).returncode:
                raise ServiceError('production_workspace_commit_missing', 404)
            fetched = self._git(root, 'fetch', '--no-tags', '--', self.remote, candidate, allowed=(0, 1, 128))
            if fetched.returncode or self._git(root, 'cat-file', '-t', candidate).stdout.strip() != b'commit':
                raise ServiceError('production_workspace_commit_missing', 404)
            if self._git(root, 'merge-base', '--is-ancestor', base, candidate, allowed=(0, 1, 128)).returncode:
                raise ServiceError('production_workspace_commit_base_changed', 409)
            expected = {
                prefix + '/' + worktree_path(name): self._git(root, 'hash-object', '--stdin', data=raw).stdout.strip()
                for name, raw in expected_files.items()
            }
            branch_base = self._git(root, 'merge-base', head, candidate).stdout.strip().decode('ascii')
            if self._tree(root, base, prefix) != expected or self._tree(root, branch_base, prefix) != expected:
                raise ServiceError('production_workspace_source_changed', 409)
            changed = self._git(root, 'diff-tree', '--no-commit-id', '-r', '--no-renames', '--name-only',
                                '-z', branch_base, candidate, '--').stdout
            if changed != source.encode('utf-8') + b'\0':
                raise ServiceError('production_workspace_shot_edit_scope_changed', 409)
            current = self._tree(root, candidate, prefix)
            identity = current.get(source)
            if not identity or not _COMMIT.fullmatch(identity) or identity == expected[source]:
                raise ServiceError('production_workspace_shot_edit_scope_changed', 409)
            object_id = identity.decode('ascii')
            size = int(self._git(root, 'cat-file', '-s', object_id).stdout)
            if not 0 < size <= 512 * 1024:
                raise ServiceError('production_workspace_shot_source_too_large', 413)
            return self._git(root, 'cat-file', 'blob', object_id).stdout
