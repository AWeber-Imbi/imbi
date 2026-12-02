# Moved from imbi-automations (ADR 0029): not yet clean under the
# repository lint rules.
# ruff: noqa: PLR2004, PLW2901, RET505, TC003
"""Git Related Functionality"""

import asyncio
import datetime
import logging
import pathlib
import re

from imbi.swarm import models, utils

LOGGER = logging.getLogger(__name__)

_run_git_command = utils.run_command

# Start each git log record with RS and end each field with NUL. Neither
# byte occurs in a name, an email, a commit message or a path, but ``|``
# and blank lines do.
_LOG_FORMAT = (
    '%x1e%H%x00%an%x00%ae%x00%cn%x00%ce%x00%at%x00%ct%x00%s%x00%b%x00'
)

# Refuse every transport except HTTPS, so a clone URL cannot use ext::
# (runs a command), file:// (reads the local disk) or SSH (the pod has
# no SSH key, ADR 0029).
_CLONE_COMMAND = (
    'git',
    '-c',
    'protocol.allow=never',
    '-c',
    'protocol.https.allow=always',
    'clone',
)


async def clone_repository(
    working_directory: pathlib.Path,
    clone_url: str,
    branch: str | None = None,
    depth: int | None = 1,
    *,
    local_mirror: bool = False,
) -> str:
    """Clone a repository to a temporary directory and return HEAD commit hash.

    ``local_mirror`` allows a ``file://`` URL: the mirror that the runner
    cloned with a credential (ADR 0029). Only the runner gives that URL,
    never the definition or GitHub.

    Args:
        working_directory: Temp directory to clone into
        clone_url: Repository clone URL (HTTPS or SSH)
        branch: Specific branch to clone (optional)
        depth: Clone depth (default: 1 for shallow clone, None for full clone)

    Returns:
        HEAD commit hash of the cloned repository

    Raises:
        RuntimeError: If git clone fails

    """
    repo_dir = working_directory / 'repository'

    LOGGER.debug('Cloning repository %s to %s', clone_url, repo_dir)

    command = [*_CLONE_COMMAND[:-1]]
    if local_mirror:
        command += ['-c', 'protocol.file.allow=always']
    command.append(_CLONE_COMMAND[-1])
    if branch:
        command.extend(['--branch', branch])
    if depth is not None:
        command.extend(['--depth', str(depth)])
    command.extend(['--', clone_url, str(repo_dir)])

    try:
        returncode, stdout, stderr = await _run_git_command(
            command,
            cwd=working_directory,
            timeout_seconds=600,  # 10 minute timeout
        )
    except TimeoutError as exc:
        raise RuntimeError(
            f'Failed to clone repository {clone_url}: {exc}'
        ) from exc

    if returncode != 0:
        raise RuntimeError(
            f'Git clone failed (exit code {returncode}): {stderr or stdout}'
        )
    LOGGER.debug('Successfully cloned repository to %s', repo_dir)

    # Get the HEAD commit hash of the cloned repository
    command = ['git', 'rev-parse', 'HEAD']
    returncode, stdout, stderr = await _run_git_command(
        command, cwd=repo_dir, timeout_seconds=30
    )

    if returncode != 0:
        # Check if this is an empty repository
        if 'unknown revision' in stderr or 'ambiguous argument' in stderr:
            LOGGER.debug('Cloned empty repository (no commits)')
            return ''
        raise RuntimeError(
            f'Git rev-parse HEAD failed (exit code {returncode}): '
            f'{stderr or stdout}'
        )

    head_commit = stdout.strip()
    LOGGER.debug('Cloned repository HEAD commit: %s', head_commit[:8])
    return head_commit


async def clone_to_directory(
    working_directory: pathlib.Path,
    clone_url: str,
    destination: pathlib.Path,
    branch: str | None = None,
    depth: int | None = None,
) -> str:
    """Clone a repository to a specific destination directory.

    Args:
        working_directory: Base working directory
        clone_url: Repository clone URL (HTTPS or SSH)
        destination: Destination subdirectory relative to working_directory
        branch: Specific branch to clone (optional)
        depth: Clone depth (None for full clone, int for shallow clone)

    Returns:
        HEAD commit hash of the cloned repository

    Raises:
        RuntimeError: If git clone fails

    """
    dest_dir = working_directory / destination

    LOGGER.debug('Cloning repository %s to %s', clone_url, dest_dir)

    command = list(_CLONE_COMMAND)
    if branch:
        command.extend(['--branch', branch])
    if depth is not None:
        command.extend(['--depth', str(depth)])
    command.extend(['--', clone_url, str(dest_dir)])

    try:
        returncode, stdout, stderr = await _run_git_command(
            command,
            cwd=working_directory,
            timeout_seconds=600,  # 10 minute timeout
        )
    except TimeoutError as exc:
        raise RuntimeError(
            f'Failed to clone repository {clone_url}: {exc}'
        ) from exc

    if returncode != 0:
        raise RuntimeError(
            f'Git clone failed (exit code {returncode}): {stderr or stdout}'
        )
    LOGGER.debug('Successfully cloned repository to %s', dest_dir)

    # Get the HEAD commit hash of the cloned repository
    command = ['git', 'rev-parse', 'HEAD']
    returncode, stdout, stderr = await _run_git_command(
        command, cwd=dest_dir, timeout_seconds=30
    )

    if returncode != 0:
        # Check if this is an empty repository
        if 'unknown revision' in stderr or 'ambiguous argument' in stderr:
            LOGGER.debug('Cloned empty repository (no commits)')
            return ''
        raise RuntimeError(
            f'Git rev-parse HEAD failed (exit code {returncode}): '
            f'{stderr or stdout}'
        )

    head_commit = stdout.strip()
    LOGGER.debug('Cloned repository HEAD commit: %s', head_commit[:8])
    return head_commit


async def add_files(working_directory: pathlib.Path) -> None:
    """Add files to git staging area.

    Args:
        working_directory: Git repository working directory

    Raises:
        RuntimeError: If git add fails

    """
    LOGGER.debug('Working directory: %s', working_directory)
    command = ['git', 'add', '--all']
    returncode, stdout, stderr = await _run_git_command(
        command, cwd=working_directory, timeout_seconds=60
    )
    LOGGER.debug('STDOUT: %s', stdout)
    if returncode != 0:
        LOGGER.error('STDERR: %s', stderr)
        raise RuntimeError(
            f'Git add failed (exit code {returncode}): {stderr or stdout}'
        )


async def remove_files(
    working_directory: pathlib.Path, files: list[str]
) -> None:
    """Remove files from git tracking and staging area.

    Args:
        working_directory: Git repository working directory
        files: List of file paths relative to working directory

    Raises:
        RuntimeError: If git rm fails

    """
    if not files:
        LOGGER.debug('No files to remove from git tracking')
        return

    LOGGER.debug('Removing %d files from git tracking', len(files))

    # Use git rm with multiple files
    command = ['git', 'rm', '--', *files]

    returncode, stdout, stderr = await _run_git_command(
        command, cwd=working_directory, timeout_seconds=60
    )

    if returncode != 0:
        raise RuntimeError(
            f'Git rm failed (exit code {returncode}): {stderr or stdout}'
        )

    LOGGER.debug('Successfully removed %d files from git tracking', len(files))


async def commit_changes(
    working_directory: pathlib.Path,
    message: str,
    user_name: str | None = None,
    user_email: str | None = None,
    trailers: list[str] | None = None,
) -> str:
    """Commit staged changes to git repository.

    Args:
        working_directory: Git repository working directory
        message: Commit message
        user_name: Commit author name (default: None)
        user_email: Commit author email (default: None)
        trailers: ``Key: value`` trailers to append (default: None)

    Returns:
        Commit SHA hash

    Raises:
        RuntimeError: If git commit fails

    """
    # Ensure commit message has imbi-automations prefix
    if not message.startswith('imbi-automations:'):
        message = f'imbi-automations: {message}'

    with (working_directory.parent / 'commit-msg.txt').open(
        'w', encoding='utf-8'
    ) as f:
        f.write(message)

    command = ['git', 'commit', '-F', '../commit-msg.txt']

    # Add author information if provided
    if user_name and user_email:
        command.extend(['--author', f'{user_name} <{user_email}>'])

    for trailer in trailers or []:
        command.extend(['--trailer', trailer])

    command += ['--all']

    returncode, stdout, stderr = await _run_git_command(
        command, cwd=working_directory, timeout_seconds=60
    )

    if returncode != 0:
        # Check if it's just "nothing to commit"
        if 'nothing to commit' in stderr or 'nothing to commit' in stdout:
            LOGGER.debug('No changes to commit')
            return ''

        raise RuntimeError(
            f'Git commit failed (exit code {returncode}): {stderr or stdout}'
        )

    # Extract commit SHA from output
    commit_sha = ''
    if stdout:
        # Git commit output typically starts with [branch commit_sha]
        sha_match = re.search(r'\[.*?([a-f0-9]{7,40})\]', stdout)
        if sha_match:
            commit_sha = sha_match.group(1)

    LOGGER.debug(
        'Successfully committed changes: %s', commit_sha or 'unknown SHA'
    )
    return commit_sha


async def create_branch(
    working_directory: pathlib.Path, branch_name: str, checkout: bool = True
) -> None:
    """Create a new git branch.

    Args:
        working_directory: Git repository working directory
        branch_name: Name of the new branch to create
        checkout: Whether to checkout the new branch (default: True)

    Raises:
        RuntimeError: If git branch creation fails

    """
    command = (
        ['git', 'checkout', '-b', branch_name]
        if checkout
        else ['git', 'branch', branch_name]
    )

    LOGGER.debug(
        'Creating branch %s in %s (checkout: %s)',
        branch_name,
        working_directory,
        checkout,
    )

    returncode, stdout, stderr = await _run_git_command(
        command, cwd=working_directory, timeout_seconds=30
    )

    if returncode != 0:
        raise RuntimeError(
            f'Git branch creation failed (exit code {returncode}): '
            f'{stderr or stdout}'
        )

    LOGGER.debug('Successfully created branch %s', branch_name)


async def get_current_branch(working_directory: pathlib.Path) -> str:
    """Get the current git branch name.

    Args:
        working_directory: Git repository working directory

    Returns:
        Current branch name

    Raises:
        RuntimeError: If git branch query fails

    """
    command = ['git', 'branch', '--show-current']

    returncode, stdout, stderr = await _run_git_command(
        command, cwd=working_directory, timeout_seconds=30
    )

    if returncode != 0:
        raise RuntimeError(
            f'Git branch query failed (exit code {returncode}): '
            f'{stderr or stdout}'
        )

    branch_name = stdout.strip()
    LOGGER.debug('Current branch: %s', branch_name)
    return branch_name


async def get_commit_messages_since_branch(
    working_directory: pathlib.Path, base_branch: str = 'main'
) -> list[str]:
    """Get commit messages since branching from base branch.

    Args:
        working_directory: Git repository working directory
        base_branch: Base branch to compare against (default: 'main')

    Returns:
        List of commit messages since branching

    Raises:
        RuntimeError: If git log fails

    """
    command = ['git', 'log', f'{base_branch}..HEAD', '--pretty=format:%s']

    returncode, stdout, stderr = await _run_git_command(
        command, cwd=working_directory, timeout_seconds=30
    )

    if returncode != 0:
        # If base_branch doesn't exist, try origin/main
        if 'unknown revision' in stderr.lower():
            command = [
                'git',
                'log',
                f'origin/{base_branch}..HEAD',
                '--pretty=format:%s',
            ]
            returncode, stdout, stderr = await _run_git_command(
                command, cwd=working_directory, timeout_seconds=30
            )

        if returncode != 0:
            raise RuntimeError(
                f'Git log failed (exit code {returncode}): {stderr or stdout}'
            )

    if not stdout.strip():
        return []

    commit_messages = [
        msg.strip() for msg in stdout.split('\n') if msg.strip()
    ]
    LOGGER.debug(
        'Found %d commit messages since %s', len(commit_messages), base_branch
    )
    return commit_messages


async def _get_commits_with_keyword(
    working_directory: pathlib.Path, keyword: str
) -> list[tuple[str, str]]:
    """Get all commits containing the specified keyword.

    Args:
        working_directory: Git repository working directory
        keyword: Keyword to search for in commit messages

    Returns:
        List of tuples (commit_hash, message) for matching commits

    Raises:
        RuntimeError: If git operations fail

    """
    command = [
        'git',
        'log',
        '--grep',
        keyword,
        '--format=%H %s',  # Full hash and subject
        '--all',  # Search all branches
    ]

    returncode, stdout, stderr = await _run_git_command(
        command, cwd=working_directory, timeout_seconds=30
    )

    if returncode != 0:
        raise RuntimeError(
            f'Git log failed (exit code {returncode}): {stderr or stdout}'
        )

    if not stdout.strip():
        return []

    # Parse commit lines
    matching_commits = []
    for line in stdout.strip().split('\n'):
        if line.strip():
            parts = line.strip().split(' ', 1)
            if len(parts) >= 2:
                commit_hash, message = parts[0], parts[1]
                matching_commits.append((commit_hash, message))

    return matching_commits


def _select_target_commit(
    matching_commits: list[tuple[str, str]], strategy: str
) -> str:
    """Select the target commit based on strategy.

    Args:
        matching_commits: List of (commit_hash, message) tuples
        strategy: 'before_first_match' or 'before_last_match'

    Returns:
        Target commit hash

    """
    if strategy == 'before_first_match':
        # Last in list = first chronologically
        return matching_commits[-1][0]
    else:  # before_last_match (default)
        # First in list = last chronologically
        return matching_commits[0][0]


async def _get_parent_commit(
    working_directory: pathlib.Path, commit_hash: str
) -> str | None:
    """Get the parent commit of the specified commit.

    Args:
        working_directory: Git repository working directory
        commit_hash: Commit hash to get parent of

    Returns:
        Parent commit hash, or None if no parent exists

    """
    command = ['git', 'rev-parse', f'{commit_hash}^']

    returncode, stdout, stderr = await _run_git_command(
        command, cwd=working_directory, timeout_seconds=30
    )

    if returncode != 0:
        if 'unknown revision' in stderr or 'bad revision' in stderr:
            LOGGER.warning(
                'Commit %s has no parent (likely first commit in repository)',
                commit_hash[:8],
            )
        else:
            LOGGER.warning(
                'Could not find commit before %s: %s',
                commit_hash[:8],
                stderr or stdout,
            )
        return None

    return stdout.strip() or None


async def find_commit_before_keyword(
    working_directory: pathlib.Path,
    keyword: str,
    strategy: str = 'before_last_match',
) -> str | None:
    """Find the commit hash before the last commit containing a keyword.

    Args:
        working_directory: Git repository working directory
        keyword: Keyword to search for in commit messages
        strategy: 'before_first_match' or 'before_last_match'

    Returns:
        Commit hash before the keyword match, or None if not found

    Raises:
        RuntimeError: If git operations fail

    """
    LOGGER.debug(
        'Searching for commit before "%s" keyword with strategy: %s',
        keyword,
        strategy,
    )

    # Get all commits containing the keyword
    matching_commits = await _get_commits_with_keyword(
        working_directory, keyword
    )

    if not matching_commits:
        LOGGER.debug('No commits found with keyword "%s"', keyword)
        return None

    # Select target commit based on strategy
    target_commit = _select_target_commit(matching_commits, strategy)

    LOGGER.debug(
        'Found %d commits with keyword "%s", using commit %s with strategy %s',
        len(matching_commits),
        keyword,
        target_commit[:8],
        strategy,
    )

    # Get the parent commit
    before_commit = await _get_parent_commit(working_directory, target_commit)

    if before_commit:
        LOGGER.debug(
            'Found commit before keyword match: %s (before %s)',
            before_commit[:8],
            target_commit[:8],
        )

    return before_commit


async def get_commits_since(
    working_directory: pathlib.Path, starting_commit: str | None
) -> models.GitCommitSummary:
    """Get detailed information about all commits since the starting commit.

    Args:
        working_directory: Git repository working directory
        starting_commit: Starting commit hash to compare from (None for
            no comparison)

    Returns:
        GitCommitSummary with detailed commit information and file changes

    Raises:
        RuntimeError: If git operations fail

    """
    LOGGER.debug(
        'Getting commits since %s in %s',
        starting_commit[:8] if starting_commit else 'None',
        working_directory,
    )

    # Get current HEAD commit
    current_commit = await get_head_commit(working_directory)

    if not starting_commit:
        # No starting commit to compare from, return empty summary
        return models.GitCommitSummary(
            total_commits=0,
            commits=[],
            files_affected=[],
            commit_range=f'None..{current_commit}',
        )

    if current_commit == starting_commit:
        # No new commits
        return models.GitCommitSummary(
            total_commits=0,
            commits=[],
            files_affected=[],
            commit_range=f'{starting_commit}..{current_commit}',
        )

    # Get commit log with detailed format
    command = [
        'git',
        '-c',
        'core.quotePath=false',
        'log',
        f'{starting_commit}..HEAD',
        f'--pretty=format:{_LOG_FORMAT}',
        '--name-status',
    ]

    returncode, stdout, stderr = await _run_git_command(
        command, cwd=working_directory, timeout_seconds=60
    )

    if returncode != 0:
        raise RuntimeError(
            f'Git log failed (exit code {returncode}): {stderr or stdout}'
        )

    if not stdout.strip():
        return models.GitCommitSummary(
            total_commits=0,
            commits=[],
            files_affected=[],
            commit_range=f'{starting_commit}..{current_commit}',
        )

    # Parse commits from output
    commits = _parse_commit_log_output(stdout)

    # Get diffs for each commit
    for commit in commits:
        await _add_diffs_to_commit(working_directory, commit)

    # Collect unique files affected
    files_affected = []
    for commit in commits:
        for file_change in commit.files_changed:
            if file_change.file_path not in files_affected:
                files_affected.append(file_change.file_path)

    return models.GitCommitSummary(
        total_commits=len(commits),
        commits=commits,
        files_affected=files_affected,
        commit_range=f'{starting_commit}..{current_commit}',
    )


async def get_head_commit(working_directory: pathlib.Path) -> str:
    """Get the current HEAD commit hash."""
    command = ['git', 'rev-parse', 'HEAD']
    returncode, stdout, stderr = await _run_git_command(
        command, cwd=working_directory, timeout_seconds=30
    )

    if returncode != 0:
        raise RuntimeError(
            f'Git rev-parse HEAD failed (exit code {returncode}): '
            f'{stderr or stdout}'
        )

    return stdout.strip()


async def _add_diffs_to_commit(
    working_directory: pathlib.Path, commit: models.GitCommit
) -> None:
    """Add diff content to each file change in a commit."""
    if not commit.files_changed:
        return

    # Get the diff for this specific commit
    command = [
        'git',
        '-c',
        'core.quotePath=false',
        'show',
        '--format=',
        commit.hash,
    ]
    returncode, stdout, stderr = await _run_git_command(
        command, cwd=working_directory, timeout_seconds=60
    )

    if returncode != 0:
        LOGGER.warning(
            'Failed to get diff for commit %s: %s',
            commit.hash[:8],
            stderr or stdout,
        )
        return

    # Parse the diff output to match with file changes
    diff_sections = _parse_diff_output(stdout)

    # Match diffs to file changes
    for file_change in commit.files_changed:
        # Look for diff section for this file
        file_diff = diff_sections.get(file_change.file_path)
        if file_diff:
            file_change.diff = file_diff


def _parse_diff_output(diff_output: str) -> dict[str, str]:
    """Parse git diff output into diffs keyed by the new file path."""
    sections: list[tuple[list[str | None], list[str]]] = []
    for line in diff_output.split('\n'):
        if line.startswith('diff --git '):
            sections.append(([_diff_header_path(line)], [line]))
        elif sections:
            sections[-1][1].append(line)
            for prefix in ('rename to ', 'copy to '):
                if line.startswith(prefix):
                    sections[-1][0][0] = line.removeprefix(prefix)
    return {path[0]: '\n'.join(lines) for path, lines in sections if path[0]}


def _diff_header_path(line: str) -> str | None:
    """Return the path of a ``diff --git a/X b/X`` header.

    The path can contain spaces, so the header cannot be split on spaces.
    A header with two different paths (a rename or a copy) gives None;
    the ``rename to`` or ``copy to`` line then gives the path.
    """
    rest = line.removeprefix('diff --git ')
    size, odd = divmod(len(rest) - 5, 2)
    if (
        not odd
        and rest.startswith('a/')
        and rest[size + 2 : size + 5] == ' b/'
        and rest[2 : size + 2] == rest[size + 5 :]
    ):
        return rest[2 : size + 2]
    return None


def _parse_commit_log_output(output: str) -> list[models.GitCommit]:
    """Parse git log output (``_LOG_FORMAT``) into GitCommit objects."""
    commits = []
    for record in output.split('\x1e'):
        parts = record.split('\x00')
        if len(parts) != 10:
            continue
        (
            commit_hash,
            author_name,
            author_email,
            committer_name,
            committer_email,
            author_ts,
            commit_ts,
            subject,
            body,
            name_status,
        ) = parts
        commit_body, trailers = _parse_commit_body_and_trailers(body.strip())
        files_changed = [
            file_change
            for line in name_status.split('\n')
            if (file_change := _parse_file_change_line(line.strip()))
        ]
        commits.append(
            models.GitCommit(
                hash=commit_hash,
                author_name=author_name,
                author_email=author_email,
                committer_name=committer_name,
                committer_email=committer_email,
                author_date=datetime.datetime.fromtimestamp(
                    int(author_ts), tz=datetime.UTC
                ),
                commit_date=datetime.datetime.fromtimestamp(
                    int(commit_ts), tz=datetime.UTC
                ),
                subject=subject,
                body=commit_body,
                trailers=trailers,
                files_changed=files_changed,
            )
        )
    return commits


def _parse_commit_body_and_trailers(body: str) -> tuple[str, dict[str, str]]:
    """Parse commit body into body text and trailers."""
    if not body.strip():
        return '', {}

    lines = body.strip().split('\n')
    trailers = {}
    body_lines = []

    # Find trailers (lines with "Key: Value" format at end of commit)
    for line in reversed(lines):
        line = line.strip()
        if ':' in line and not line.startswith(' '):
            key, value = line.split(':', 1)
            trailers[key.strip()] = value.strip()
        else:
            # Not a trailer, rest is body
            body_lines = lines[: len(lines) - len(trailers)]
            break

    return '\n'.join(body_lines).strip(), trailers


def _parse_file_change_line(line: str) -> models.GitFileChange | None:
    """Parse a git --name-status file change line."""
    if not line.strip():
        return None

    parts = line.split('\t')
    if len(parts) < 2:
        return None

    status = parts[0]

    if status.startswith('R') and len(parts) >= 3:
        # For renames: R100 old_path new_path
        old_path = parts[1]
        file_path = parts[2]
    else:
        # For other changes: M file_path
        file_path = parts[1]
        old_path = None

    return models.GitFileChange(
        status=status, file_path=file_path, old_path=old_path
    )


async def extract_file_from_commit(
    working_directory: pathlib.Path,
    source_file: pathlib.Path,
    destination_file: pathlib.Path,
    commit_keyword: str | None = None,
    search_strategy: str = 'before_last_match',
) -> bool:
    """Extract a file from a git commit to a destination path.

    Args:
        working_directory: Git repository working directory
        source_file: Path to the file in the repository
        destination_file: Path where to write the extracted file
        commit_keyword: Keyword to search for in commit messages (optional)
        search_strategy: 'before_first_match' or 'before_last_match'

    Raises:
        RuntimeError: If commit not found, file doesn't exist, or git
            operations fail

    """
    # Find the commit to extract from
    if commit_keyword:
        target_commit = await find_commit_before_keyword(
            working_directory, commit_keyword, search_strategy
        )
        if not target_commit:
            raise RuntimeError(
                f'No commit found before keyword "{commit_keyword}" '
                f'using strategy "{search_strategy}"'
            )
    else:
        # If no keyword specified, use HEAD (current commit)
        target_commit = 'HEAD'

    LOGGER.debug(
        'Extracting %s from commit %s to %s',
        source_file,
        target_commit[:8] if target_commit != 'HEAD' else 'HEAD',
        destination_file,
    )

    # Extract the file content from the target commit
    file_content = await get_file_at_commit(
        working_directory, str(source_file), target_commit
    )

    if file_content is None:
        commit_display = (
            target_commit[:8] if target_commit != 'HEAD' else 'HEAD'
        )
        LOGGER.debug(
            'File "%s" does not exist at commit %s',
            source_file,
            commit_display,
        )
        return False

    # Ensure destination directory exists
    destination_file.parent.mkdir(parents=True, exist_ok=True)

    # Write the extracted bytes, so a binary file stays intact
    destination_file.write_bytes(file_content)

    LOGGER.debug(
        'Successfully extracted %s (%d bytes) to %s',
        source_file,
        len(file_content),
        destination_file,
    )
    return True


async def get_file_at_commit(
    working_directory: pathlib.Path, file_path: str, commit_hash: str
) -> bytes | None:
    """Get the content of a file at a specific commit.

    Args:
        working_directory: Git repository working directory
        file_path: Path to the file relative to repository root
        commit_hash: Git commit hash

    Returns:
        File content as bytes, or None if file doesn't exist at that commit

    Raises:
        RuntimeError: If git operations fail

    """
    LOGGER.debug(
        'Getting content of %s at commit %s', file_path, commit_hash[:8]
    )

    command = ['git', 'show', f'{commit_hash}:{file_path}']

    returncode, stdout, stderr = await _run_git_command_bytes(
        command, cwd=working_directory, timeout_seconds=30
    )

    if returncode != 0:
        if 'does not exist' in stderr or 'exists on disk' in stderr:
            LOGGER.debug(
                'File %s does not exist at commit %s',
                file_path,
                commit_hash[:8],
            )
            return None
        else:
            raise RuntimeError(
                f'Git show failed (exit code {returncode}): {stderr or stdout}'
            )

    LOGGER.debug(
        'Retrieved %d bytes of content for %s at commit %s',
        len(stdout),
        file_path,
        commit_hash[:8],
    )

    return stdout


async def _run_git_command_bytes(
    command: list[str], cwd: pathlib.Path, timeout_seconds: float
) -> tuple[int, bytes, str]:
    """Run a git command and return its stdout as bytes, not text.

    ``utils.run_command`` decodes stdout as UTF-8, which fails for the
    content of a binary file.

    Raises:
        RuntimeError: If the command times out

    """
    process = await asyncio.create_subprocess_exec(
        *command,
        cwd=cwd,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        stdout, stderr = await asyncio.wait_for(
            process.communicate(), timeout=timeout_seconds
        )
    except TimeoutError as exc:
        process.kill()
        await process.wait()
        raise RuntimeError(
            f'{" ".join(command)} timed out after {timeout_seconds} seconds'
        ) from exc
    return (
        process.returncode or 0,
        stdout,
        stderr.decode('utf-8', errors='replace'),
    )


# The tree of a repository with no commit, to diff an empty clone.
EMPTY_TREE = '4b825dc642cb6eb9a060e54bf8d69288fbee4904'


async def diff_since(
    working_directory: pathlib.Path, starting_commit: str | None
) -> tuple[str, str]:
    """Return the patch and the diff stat of HEAD since a commit.

    This is the result of a dry run: the commits of the run, which a
    real run pushes.

    Raises:
        RuntimeError: If git diff fails

    """
    returncode, _stdout, _stderr = await _run_git_command(
        ['git', 'rev-parse', '--verify', '--quiet', 'HEAD'],
        cwd=working_directory,
        timeout_seconds=30,
    )
    if returncode != 0:
        # HEAD is unborn: an empty clone where the run made no commit
        return '', ''
    base = starting_commit or EMPTY_TREE
    output: list[str] = []
    for options in (['--binary'], ['--stat']):
        returncode, stdout, stderr = await _run_git_command(
            ['git', 'diff', *options, base, 'HEAD'],
            cwd=working_directory,
            timeout_seconds=120,
        )
        if returncode != 0:
            raise RuntimeError(
                f'Git diff failed (exit code {returncode}): {stderr or stdout}'
            )
        output.append(stdout)
    return output[0], output[1]
