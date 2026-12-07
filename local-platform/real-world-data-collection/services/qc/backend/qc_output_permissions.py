"""Opt-in POSIX sharing of Episode outputs, never the raw/QC/cache stores.

CPFS may not implement default ACLs. Set permissions at publication instead of
changing the server's umask (which would also expose unrelated sidecar files).
Descriptor-relative operations refuse symbolic links and hard-linked files.
"""
from contextlib import contextmanager
import os
from pathlib import Path
import stat


def _chmod_if_needed(descriptor, mode):
    # Existing shared directories do not need a metadata write. On CPFS a
    # redundant fchmod can wait behind unrelated directory mutations.
    # Descriptor-based no-follow confinement remains enforced by callers.
    if stat.S_IMODE(os.fstat(descriptor).st_mode) != mode:
        os.fchmod(descriptor, mode)


def _location(root, path):
    if os.name != "posix":
        raise RuntimeError("shared Episode output requires a POSIX filesystem")
    root = Path(os.path.abspath(root))
    path = Path(os.path.abspath(path))
    if root == Path(root.anchor):
        raise ValueError("cannot share a filesystem root")
    if root.resolve() != root:
        raise ValueError("shared output root must not contain symbolic links")
    try:
        relative = path.relative_to(root)
    except ValueError:
        raise ValueError("permission target must stay inside Episode output root") from None
    return root, relative.parts


@contextmanager
def _directory(root, parts=()):
    try:
        info = root.lstat()
    except FileNotFoundError:
        root.mkdir(exist_ok=True)
    else:
        if not stat.S_ISDIR(info.st_mode):
            raise ValueError("shared output root must be a real directory")
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    descriptor = os.open(root, flags)
    try:
        _chmod_if_needed(descriptor, 0o777)
        for name in parts:
            try:
                info = os.stat(name, dir_fd=descriptor, follow_symlinks=False)
            except FileNotFoundError:
                try:
                    os.mkdir(name, mode=0o777, dir_fd=descriptor)
                except FileExistsError:
                    pass
            else:
                if not stat.S_ISDIR(info.st_mode):
                    raise ValueError("shared output path must be a real directory")
            child = os.open(name, flags, dir_fd=descriptor)
            os.close(descriptor)
            descriptor = child
            _chmod_if_needed(descriptor, 0o777)
        yield descriptor
    finally:
        os.close(descriptor)


def prepare_shared_output_root(root):
    """Create/share this dedicated root only; do not chmod its parents."""
    root, parts = _location(root, root)
    with _directory(root, parts):
        pass


def prepare_shared_output_directory(root, directory):
    """Create/share an internal directory chain without scanning siblings."""
    root, parts = _location(root, directory)
    with _directory(root, parts):
        pass


def _share_entry(parent_fd, name):
    # O_NONBLOCK avoids hanging on a malicious FIFO in a writable output tree.
    descriptor = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK,
                         dir_fd=parent_fd)
    try:
        info = os.fstat(descriptor)
        if stat.S_ISDIR(info.st_mode):
            _chmod_if_needed(descriptor, 0o777)
            for child in os.listdir(descriptor):
                _share_entry(descriptor, child)
        elif stat.S_ISREG(info.st_mode) and info.st_nlink == 1:
            _chmod_if_needed(descriptor, 0o666)
        else:
            raise ValueError("only unlinked regular files and directories may be shared")
    finally:
        os.close(descriptor)


def make_shared_output_tree(root, path):
    """Share a single file/tree and its internal parents (dirs 777/files 666)."""
    root, parts = _location(root, path)
    with _directory(root, parts[:-1]) as descriptor:
        if parts:
            _share_entry(descriptor, parts[-1])
        else:
            for child in os.listdir(descriptor):
                _share_entry(descriptor, child)
