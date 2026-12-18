#!/usr/bin/env python3
# -*- coding: utf-8 -*-
r"""
``shellutils``: System calls with STDOUT capture, SFTP, and more
==================================================================

This module mainly provides two types of tools:

    *   convenience functions that wrap :class:`subprocess.Popen` that
        simplify common use cases and
    *   classes like :class:`Shell` and :class:`SSH` that create
        persistent processes, usually logged into a remote host.

The convenience functions include

    * :func:`call`
    * :func:`call_o`
    * :func:`call_oe`
    * :func:`call_q`
    * :func:`check_o`

Essentially each of these functions create an instance of
:class:`subprocess.Popen` and then call
:func:`subprocess.Popen.communicate`. They are all calls to
:func:`_call` but with different defaults and outputs for each case. The
``o`` stands for "output," as in STDOUT will be captured. The ``e`` is
for "error," referring to STDERR capture, and ``q`` is for "quiet,"
meaning that by default both STDOUT and STDERR will be suppressed.

Finally, :func:`check_o` is very similar to
:func:`subprocess.check_output`; it will capture STDOUT by default, but
it will also raise an exception if tne command's return code is nonzero.
All of these functions can also be used to execute a command on a remote
host using the *host* keyword argument.

The second category is collection of persistent-process classes:

*   :class:`SSH`
*   :class:`Shell`
*   :class:`SFTP`
*   :class:`SSHPortal`

The first works by logging into a remote host and creating a process so
that you can run a sequence of commands there. It starts with a

.. code-block:: bash

    ssh -q {host} {shell}

command, for example

.. code-block:: bash

    ssh -q pfe bash

It then sets STDIN, STDOUT, and STDERR of this process to be
non-blocking so that you can run multiple commands and query STDOUT and
the others more than one time.

The second class, :class:`Shell`, works in a similar way but on the
local host. It can be convenient because a :class:`Shell` instance has
its own current working directory. It also enables writing code for
which remote hosts and local hosts can share the vast majority of their
code.

:class:`SFTP` is a similar class that starts an SFTP session to a remote
host and behaves much like the system ``sftp`` itself. However, users
will generally prefer the fourth class to using this one directly.

The :class:`SSHPortal` is simply a combination of :class:`SSH` and
:class:`SFTP`. More specifically, it's a new class that have an instance
of both :class:`SSH` and :class:`SFTP` as attributes. Although this
requires two logins, it is usually preferable because it allows the
:class:`SSH` instance to do detailed checks and can create folders with
complex file permissions, while the :class:`SFTP` is used for the actual
transfer of data.

You can instantiate any of these classes (except :class:`Shell`, which
usually takes no arguments) by just giving it the name of the remote
host as a single positional parameter.

.. code-block:: python

    proc = SSH("pfe")

These classes provide several common functions, such as
:func:`SSH.listdir`, :func:`SSH.chdir`, :func:`SFTP.cd_local`, and
:func:`SSHPortal.get` and :func:`SSHPortal.put`. But they (except for
:class:`SFTP`) also have generic :func:`run` commands that allow for
running arbitrary code by writing the command to STDIN.
"""

# Standard library
import base64
import os
import posixpath
import re
import shutil
import socket
import sys
import time
from subprocess import Popen, PIPE


# Default encoding based on OS
if os.name == "nt":  # pragma no cover
    # Standard library imports
    import msvcrt
    from ctypes import byref, windll
    from ctypes.wintypes import DWORD, HANDLE, LPDWORD
    # Unicode is non-standard on Windows
    DEFAULT_ENCODING = "ascii"
    # Function to modify state of Windows pipes
    SetNamedPipeHandleState = windll.kernel32.SetNamedPipeHandleState
    SetNamedPipeHandleState.argtypes = [HANDLE, LPDWORD, LPDWORD, LPDWORD]
    # Flag for non-blocking read
    PIPE_NOWAIT = DWORD(1)
else:  # nt no cover
    DEFAULT_ENCODING = "utf-8"


# Wait times and effort counters
SLEEP_TIME = 0.2
SLEEP_STDOUT = 0.02
SLEEP_PROGRESS = 0.1
N_TIMEOUT = 100
# Number of times to log back in after a dropped connection
N_RECONNECT = 3
# Max bytes per read from a subprocess pipe
READ_CHUNK = 65536
# Max bytes of unclaimed SFTP STDOUT/STDERR to keep around
MAX_BUFFER = 1048576

# Extra options for ``ssh`` and ``sftp``; keepalives make a dead
# connection exit (so it can be detected and reopened) instead of hanging
SSH_OPTS = (
    "-o", "ServerAliveInterval=30",
    "-o", "ServerAliveCountMax=4",
)

# Suffix for files during transfer
PART_EXT = ".part"

# STDERR from ``sftp`` after the sentinel command "echo"
_SFTP_SENTINEL = b"Invalid command."

# Regular expression for deciding if a path is local
REGEX_HOST2 = re.compile(r"((?P<host>[A-Za-z][A-Za-z0-9-.]+):)?(?P<path>.+)$")
REGEX_HOST1 = re.compile(
    r"ssh://(?P<host>[A-Za-z][A-Za-z0-9-.]+)(?P<path>/.+)$")


# Standard messages
_LPWD_PREFIX = "Local working directory: "
_PWD_PREFIX = "Remote working directory: "

# Disallowed characters
_FILENAME_MAXCHARS = 255
_FILENAME_CHAR_DENYLIST = frozenset(
    '/"\\|:*?<>,;=' +
    bytes(list(range(32)) + [127]).decode("ascii"))
_DIRNAME_CHAR_DENYLIST = frozenset(
    '"|:*?<>,;=' +
    bytes(list(range(32)) + [127]).decode("ascii"))
_GLOBNAME_CHAR_DENYLIST = frozenset(
    '"|:<>,;=' +
    bytes(list(range(32)) + [127]).decode("ascii"))

# Only show progress (by default) if STDOUT connected to a terminal
TTY = os.isatty(sys.stdout.fileno())


# Dynamic version of TTY check (safer for tests, redirected STDOUT)
def _stdout_is_tty() -> bool:
    r"""Check if STDOUT is currently connected to a terminal

    :Call:
        >>> tty = _stdout_is_tty()
    :Outputs:
        *tty*: ``True`` | ``False``
            Whether STDOUT is an interactive terminal *right now*
    :Versions:
        * 2026-10-16 ``@ddalle``: v1.0
    """
    return hasattr(sys.stdout, "isatty") and sys.stdout.isatty()


# Status message for reconnecting
def _warn_reconnect(host, err, n: int):
    # Get last line of error message
    msg = str(err).strip().split("\n")[-1]
    sys.stderr.write(
        "Connection to '%s' lost (%s); reconnecting (attempt %i of %i)\n"
        % (host, msg, n, N_RECONNECT))
    sys.stderr.flush()


# Format STDERR for error message
def _fmt_errmsg(errmsg) -> str:
    return (":\n  " + errmsg.replace("\n", "\n  ")) if errmsg else ""


# Keep only the tail of a long buffer
def _trim_buffer(buf: bytes) -> bytes:
    return buf[-MAX_BUFFER:] if len(buf) > MAX_BUFFER else buf


# Track working directory on remote (always POSIX) host
def _join_remote(cwd, path: str) -> str:
    # Relative to current dir; ``None`` means initial (home) dir
    return posixpath.normpath(posixpath.join(cwd or "", path))


# Function to set a pipe to non-blocking read
def set_nonblocking(fp):
    # Check operating system
    if os.name == "nt":  # pragma no cover
        # Windows handle
        h = msvcrt.get_osfhandle(fp.fileno())
        # Set non-blocking mode
        SetNamedPipeHandleState(h, byref(PIPE_NOWAIT), None, None)
    else:
        # Posix
        os.set_blocking(fp.fileno(), False)


# Error class
class ShellutilsError(BaseException):
    pass


# Filename error
class ShellutilsFilenameError(ValueError, ShellutilsError):
    r"""Error class for invalid file names"""
    pass


class ShellutilsFileExistsError(FileExistsError, ShellutilsError):
    r"""Error class for already existing file"""
    pass


class ShellutilsFileNotFoundError(FileNotFoundError, ShellutilsError):
    r"""Error class for file/folder not found"""
    pass


class ShellutilsIsADirectoryError(IsADirectoryError, ShellutilsError):
    r"""Error class for attempting to access folder as if a file"""
    pass


class ShellutilsSSHError(RuntimeError, ShellutilsError):
    r"""Error class for a dead or failed SSH/SFTP subprocess"""
    pass


class ShellutilsTransferError(RuntimeError, ShellutilsError):
    r"""Error class for SFTP transfer that finished w/o expected result"""
    pass


# Special class for file transfer
class SSHPortal(object):
    r"""Combined SSH and SFTP interface

    This class works by logging into a remote host twice, once for a
    shell (SSH) and another for SFTP.

    :Call:
        >>> portal = SSHPortal(host, cwd=None, encoding="utf-8")
    :Inputs:
        *host*: :class:`str`
            Name of remote host to log into
        *cwd*: {``None``} | :class:`str`
            Optional initial absolute path of shell on *host*
        *encoding*: {``"utf-8"``} | :class:`str`
            Text encoding choice
    :Outputs:
        *portal*: :class:`SSHPortal`
            Combined SSH and SFTP interface
    :Attributes:
        * :attr:`cwd`
        * :attr:`sftp`
        * :attr:`ssh`
    """
   # --- Class attributes ---
    # Allowed instance attributes
    __slots__ = (
        "cwd",
        "sftp",
        "ssh",
    )

   # --- __dunder__ ---
    # Initialization
    def __init__(self, host: str, cwd=None, encoding=DEFAULT_ENCODING):
        r"""Initialization method"""
        # Open both processes
        #: :class:`SFTP` -- File transfer interface for this instance
        self.sftp = SFTP(host, encoding=encoding)
        #: :class:`SSH` -- Remote shell interface for this instance
        self.ssh = SSH(host, encoding=encoding)
        # Default working directory
        if cwd is None:
            cwd = os.getcwd()
        #: :class:`str` -- Initial local working directory
        self.cwd = cwd

   # --- Transfer ---
    def put(self, flocal: str, fremote=None, wait=True, **kw):
        r"""Transfer a file from local to remote host

        If either connection drops during the transfer, both are
        reopened and the transfer is retried (up to *N_RECONNECT*
        times).

        :Call:
            >>> portal.put(flocal, fremote=None, wait=True, **kw)
        :Inputs:
            *portal*: :class:`SSHPortal`
                Combined SSH and SFTP interface
            *flocal*: :class:`str`
                Name of local file to send
            *fremote*: {``None``} | :class:`str`
                Name of destination file on remote host; if ``None``,
                then ``os.path.basename(flocal)``
            *wait*: {``True``} | ``False``
                Option to block (wait) until transfer completes
            *progress*: {``None``} | ``True`` | ``False``
                Option to display transfer progress percentage; default
                is to show progress if and only if STDOUT is a terminal
            *fprog*: {``None``} | :class:`str`
                File name to show during transfer; default is *flocal*
                truncated to fit in current terminal width
        :Raises:
            * :class:`ShellutilsTransferError` if the transfer finishes
              but the remote file is not the right size
            * :class:`ShellutilsSSHError` if connection can't be kept
        :Versions:
            * 2023-01-03 ``@ddalle``: v1.0
            * 2026-10-16 ``@ddalle``: v1.1; fix *progress* default to
                honor TTY (was *wait*, which showed progress in log
                files and other non-terminal STDOUT)
            * 2026-12-18 ``@ddalle``: v1.2; reconnect on dropped
                connection; detect completion and errors from SFTP
        """
        # Process options
        progress = kw.get("progress")
        fprog = kw.get("fprog")
        # Check for local file
        self.assert_isfile_local(flocal)
        # Get default remote file name
        if fremote is None:
            # Just use last portion (no folder names)
            fremote = os.path.basename(flocal)
        # Transfer, retrying after reconnect if needed
        self._retry(
            self._put, flocal, fremote, wait, progress=progress, fprog=fprog)

    def get(self, fremote: str, flocal=None, wait=True, **kw):
        r"""Transfer a file from remote to local host

        If either connection drops during the transfer, both are
        reopened and the transfer is retried (up to *N_RECONNECT*
        times).

        :Call:
            >>> portal.get(fremote, flocal=None, wait=True, **kw)
        :Inputs:
            *portal*: :class:`SSHPortal`
                Combined SSH and SFTP interface
            *fremote*: :class:`str`
                Name of remote file to send
            *flocal*: {``None``} | :class:`str`
                Name of destination file on local host; if ``None``,
                then ``os.path.basename(fremote)``
            *wait*: {``True``} | ``False``
                Option to block (wait) until transfer completes
            *progress*: {``None``} | ``True`` | ``False``
                Option to display transfer progress percentage; default
                is to show progress if and only if STDOUT is a terminal
            *fprog*: {``None``} | :class:`str`
                File name to show during transfer; default is *fremote*
                truncated to fit in current terminal width
        :Raises:
            * :class:`ShellutilsTransferError` if the transfer finishes
              but the local file is not the right size
            * :class:`ShellutilsSSHError` if connection can't be kept
        :Versions:
            * 2023-01-03 ``@ddalle``: v1.0
            * 2026-10-16 ``@ddalle``: v1.1; fix *progress* default to
                honor TTY (was *wait*, which showed progress in log
                files and other non-terminal STDOUT)
            * 2026-12-18 ``@ddalle``: v1.2; reconnect on dropped
                connection; detect completion and errors from SFTP
        """
        # Process options
        progress = kw.get("progress")
        fprog = kw.get("fprog")
        # Default local file name
        if flocal is None:
            # Use last portion (no folder names) (always Linux remote)
            flocal = posixpath.basename(fremote)
        # Transfer, retrying after reconnect if needed
        self._retry(
            self._get, fremote, flocal, wait, progress=progress, fprog=fprog)

    def reconnect(self):
        r"""Log back in to both SSH and SFTP, restoring working dirs

        :Call:
            >>> portal.reconnect()
        :Inputs:
            *portal*: :class:`SSHPortal`
                Combined SSH and SFTP interface
        :Versions:
            * 2026-12-18 ``@ddalle``: v1.0
        """
        self.ssh.reconnect()
        self.sftp.reconnect()

    def _retry(self, func, *a, **kw):
        # Try the operation; log back in if the connection drops
        for n in range(N_RECONNECT + 1):
            try:
                return func(*a, **kw)
            except ShellutilsSSHError as err:
                # Give up if out of retries or never connected at all
                if n >= N_RECONNECT or not (self.ssh._ok or self.sftp._ok):
                    raise
                _warn_reconnect(self.sftp.host, err, n + 1)
                self.reconnect()

    def _put(self, flocal, fremote, wait, progress=None, fprog=None):
        # Without waiting, can't check result; copy directly
        if not wait:
            self.ssh.newfile(fremote)
            self.ssh.wait()
            self.sftp.put(flocal, fremote)
            return
        # Upload to temporary name so *fremote* is never partial
        ftmp = fremote + PART_EXT
        # Create a new file on remote host w/ correct permissions
        self.ssh.newfile(ftmp)
        self.ssh.wait()
        # Now copy the file
        self.sftp.put(flocal, ftmp)
        # Wait for transfer to finish
        try:
            self._wait_put(flocal, ftmp, progress=progress, fprog=fprog)
        except ShellutilsTransferError:
            # Clean up partial file
            self.ssh.run('rm -f "%s"' % ftmp)
            self.ssh.wait()
            raise
        # Move into place (keeps permissions of *ftmp*)
        ierr, _, stderr = self.ssh.communicate(
            'mv -f "%s" "%s"' % (ftmp, fremote))
        if ierr:
            raise ShellutilsTransferError(
                "Failed to move '%s' to '%s' on remote%s" %
                (ftmp, fremote, _fmt_errmsg(stderr)))

    def _get(self, fremote, flocal, wait, progress=None, fprog=None):
        # Check for remote file
        self.ssh.assert_isfile(fremote)
        # Without waiting, can't check result; copy directly
        if not wait:
            if self.isfile_local(flocal):
                self.remove_local(flocal)
            self.sftp.get(fremote, flocal)
            return
        # Download to temporary name so *flocal* is never partial
        ftmp = flocal + PART_EXT
        # Delete local file if present
        if self.isfile_local(ftmp):
            self.remove_local(ftmp)
        # Copy the file
        self.sftp.get(fremote, ftmp)
        # Wait for transfer to finish
        try:
            self._wait_get(fremote, ftmp, progress=progress, fprog=fprog)
        except ShellutilsTransferError:
            # Clean up partial file
            if self.isfile_local(ftmp):
                self.remove_local(ftmp)
            raise
        # Delete local file if present (os.replace() fails on Windows if
        # it's read-only)
        if self.isfile_local(flocal):
            self.remove_local(flocal)
        # Move into place
        os.replace(self.abspath_local(ftmp), self.abspath_local(flocal))

    def _wait_get(self, fremote: str, flocal: str, progress=None, fprog=None):
        # Default progress option: show only if STDOUT is a terminal
        if progress is None:
            progress = _stdout_is_tty()
        # Default name to use in progress indicator
        if fprog is None:
            # Use the base file name on the remote (source) side
            fprog = posixpath.basename(fremote)
        # Truncate
        fprog = self._trunc8_fname(fprog, 8)
        # Size of source file
        size_r = self._getsize_r(fremote)
        # Wait for SFTP to finish, showing progress if requested
        errmsg = self._wait_sftp(
            lambda: self._getsize_l(flocal), size_r, progress, fprog)
        # Make sure we got the whole file (-1 if missing)
        size_l = self._getsize_l(flocal, -1)
        if size_l != size_r:
            raise ShellutilsTransferError(
                "Download of '%s' incomplete (%i of %i bytes)%s" %
                (fremote, size_l, size_r, _fmt_errmsg(errmsg)))

    def _wait_put(self, flocal: str, fremote: str, progress=None, fprog=None):
        # Default progress option: show only if STDOUT is a terminal
        if progress is None:
            progress = _stdout_is_tty()
        # Default name to use in progress indicator
        if fprog is None:
            # Use the base file name on the remote (source) side
            fprog = os.path.basename(flocal)
        # Truncate
        fprog = self._trunc8_fname(fprog, 8)
        # Size of source file
        size_l = self._getsize_l(flocal)
        # Wait for SFTP to finish, showing progress if requested
        errmsg = self._wait_sftp(
            lambda: self._getsize_r(fremote), size_l, progress, fprog)
        # Make sure the whole file got there (-1 if missing)
        size_r = self._getsize_r(fremote, -1)
        if size_r != size_l:
            raise ShellutilsTransferError(
                "Upload of '%s' incomplete (%i of %i bytes)%s" %
                (flocal, size_r, size_l, _fmt_errmsg(errmsg)))

    def _wait_sftp(self, getsize, size, progress, fprog):
        # Queue marker after the transfer; SFTP is done when it responds
        self.sftp._send_sentinel()
        # Poll interval; start small so tiny files go quickly
        dt = SLEEP_STDOUT
        # Loop until SFTP finishes
        while True:
            # Check if SFTP has finished (raises if SFTP died)
            done, errmsg = self.sftp._poll_sentinel()
            # Progress indicator
            if progress:
                # Get size of target file so far
                n = size if done else getsize()
                prog_fraction = (100 * n) // max(1, size)
                sys.stdout.write("%s: %3s%%\r" % (fprog, prog_fraction))
                sys.stdout.flush()
            # Exit loop
            if done:
                break
            # Wait before doing this again
            time.sleep(dt)
            dt = min(SLEEP_PROGRESS, 2*dt)
        # Clean up prompt
        if progress:
            sys.stdout.write("\n")
            sys.stdout.flush()
        # Output
        return errmsg

    def _trunc8_fname(self, fname: str, n: int) -> str:
        # Length of current name
        l0 = len(fname)
        # Max width allowed (right now)
        maxwidth = shutil.get_terminal_size().columns - n
        # Check if truncation needed
        if l0 < maxwidth:
            # Use existing name
            return fname
        # Try to get leading folder
        if "/" in fname:
            # Get first folder, then everything else
            part1, part2 = fname.split("/", 1)
            # Try to truncate this
            fname = part1 + "/..." + part2[4 + len(part1) - maxwidth:]
        # Just truncate file name from end
        fname = fname[-maxwidth:]
        # Output
        return fname

   # --- Control ---
    def chdir_local(self, fdir: str):
        r"""Change the local working directory

        :Call:
            >>> portal.chdir_remote(fdir)
        :Inputs:
            *portal*: :class:`SSHPortal`
                Combined remote shell and file transfer portal
            *fdir*: :class:`str`
                Name of remote path, relative or absolute
        :Versions:
            * 2022-12-19 ``@ddalle``: v1.0
            * 2023-08-12 ``@ddalle``: v1.1; one less line for testing
        """
        # Absolute path (temp)
        fabs = fdir
        # Check if relative
        if not os.path.isabs(fdir):
            # Relative to *cwd*
            fabs = os.path.join(self.cwd, fdir)
        # Assert folder exists
        if not os.path.isdir(fabs):
            raise ShellutilsFileNotFoundError(
                'No such file or directory "%s"' % fdir)
        # Change local location on SFTP
        self.sftp.cd_local(fdir.replace(os.sep, "/"))

    def chdir_remote(self, fdir: str):
        r"""Change the remote working directory

        :Call:
            >>> portal.chdir_remote(fdir)
        :Inputs:
            *portal*: :class:`SSHPortal`
                Combined remote shell and file transfer portal
            *fdir*: :class:`str`
                Name of remote path, relative or absolute
        :Versions:
            * 2022-12-19 ``@ddalle``: v1.0
        """
        # Change shell on both locations
        self.ssh.chdir(fdir)
        self.sftp.cd_remote(fdir)

    def close(self):
        r"""Close both SSH and SFTP shells, waiting for running commands

        :Call:
            >>> portal.close()
        :Inputs:
            *portal*: :class:`SSHPortal`
                Combined remote shell and file transfer portal
        :Versions:
            * 2022-12-19 ``@ddalle``: v1.0
        """
        self.ssh.close()
        self.sftp.close()

   # --- File stats ---
    def abspath_local(self, fname: str) -> str:
        r"""Return absolute path to local file/folder

        :Call:
            >>> fabs = portal.abspath_local(fname)
        :Inputs:
            *portal*: :class:`SSHPortal`
                Combined remote shell and file transfer portal
            *fname*: :class:`str`
                Local path to file/folder
        :Outputs:
            *fabs*: :class:`str`
                Local absolute path to *fname*
        """
        # Check input
        if os.path.isabs(fname):
            # Already absolute
            return fname
        else:
            # Prepend with working directory
            return os.path.join(self.cwd, fname)

    def assert_isfile_local(self, fname: str):
        r"""Assert that a file exists locally

        :Call:
            >>> portal.assert_isfile_local(fname)
        :Inputs:
            *portal*: :class:`SSHPortal`
                Combined remote shell and file transfer portal
            *fname*: :class:`str`
                Path to local file
        :Raises:
            :class:`ShellutilsFileNotFoundError` if *fname* does not
            exist relative to *portal.cwd*
        """
        # Check for file
        if not self.isfile_local(fname):
            raise ShellutilsFileNotFoundError(
                'No such file or folder "%s"' % fname)

    def getsize_local(self, fname: str) -> int:
        r"""Get size of local file

        :Call:
            >>> st_size = portal.getsize_local(fname)
        :Inputs:
            *portal*: :class:`SSHPortal`
                Combined remote shell and file transfer portal
            *fname*: :class:`str`
                Name of local file
        :Outputs:
            *st_size*: :class:`int`
                Size of file in bytes
        """
        # Check for local file
        self.assert_isfile_local(fname)
        # Absolutize path
        fabs = self.abspath_local(fname)
        # Get size
        return os.path.getsize(fabs)

    def getsize_remote(self, fname: str) -> int:
        r"""Get size of remote file

        :Call:
            >>> st_size = portal.getsize_local(fname)
        :Inputs:
            *portal*: :class:`SSHPortal`
                Combined remote shell and file transfer portal
            *fname*: :class:`str`
                Name of remote file
        :Outputs:
            *st_size*: :class:`int`
                Size of file in bytes
        """
        # Get size of remote path
        return self.ssh.getsize(fname)

    def isfile_local(self, fname: str) -> bool:
        r"""Check if local file exists

        :Call:
            >>> is_file = portal.isfile_local(fname)
        :Inputs:
            *portal*: :class:`SSHPortal`
                Combined remote shell and file transfer portal
            *fname*: :class:`str`
                Name of local file
        :Outputs:
            *is_file*: ``True`` | ``False``
                Whether *fname* exists
        """
        # Validate file name
        validate_absfilename(fname, sep=os.sep)
        # Absolutize
        fabs = self.abspath_local(fname)
        # Check for file
        return os.path.isfile(fabs)

    def remove_local(self, fname: str):
        r"""Delete a local file, if it exists

        :Call:
            >>> portal.remove_local(fname)
        :Inputs:
            *portal*: :class:`SSHPortal`
                Combined remote shell and file transfer portal
            *fname*: :class:`str`
                Name of local file
        """
        # Assert the file is present
        self.assert_isfile_local(fname)
        # Absolutize
        fabs = self.abspath_local(fname)
        # Remove it
        return os.remove(fabs)

    def _getsize_l(self, fname, default=0):
        r"""Get local file size but w/o errors"""
        try:
            return self.getsize_local(fname)
        except ShellutilsFileNotFoundError:
            return default

    def _getsize_r(self, fname, default=0):
        r"""Get remote file size but w/o errors"""
        try:
            return self.getsize_remote(fname)
        except ShellutilsFileNotFoundError:
            return default


# Base class for SSH, used for both SSH and SFTP
class SSHBase(object):
    r"""Base class for both :class:`SSH` and :class:`SFTP`

    This class does not have an :func:`__init__` method
    """
    # Close the portal
    def close(self):
        r"""Close SSH process

        :Call:
            >>> ssh.close()
        :Inputs:
            *ssh*: :class:`SSH`
                Persistent SSH subprocess
        :Versions:
            * 2022-12-19 ``@ddalle``: v1.0
            * 2026-12-18 ``@ddalle``: v1.1; don't reconnect to exit
        """
        # Run the exit command for good measure
        if self.proc.poll() is None:
            try:
                self._write("exit")
            except (ValueError, OSError, ShellutilsSSHError):
                # Can't run "exit" if STDIN pipe is already broken/closed
                pass
        # Run but wait for any transfers to finish
        try:
            self.proc.communicate()
        except (ValueError, OSError):
            pass

    def reconnect(self):
        r"""Kill current process (if any) and log in again

        The working directory (and for :class:`SFTP`, also the local
        working directory) is restored after logging back in.

        :Call:
            >>> ssh.reconnect()
        :Inputs:
            *ssh*: :class:`SSHBase`
                Persistent SSH subprocess
        :Versions:
            * 2026-12-18 ``@ddalle``: v1.0
        """
        # Get rid of old process
        self._kill()
        # Start a new one
        self._start()
        # Restore state, e.g. working directory
        self._restore()

    def _start(self):
        r"""Start subprocess (implemented by subclasses)"""
        raise NotImplementedError

    def _restore(self):
        r"""Restore state after :func:`reconnect`"""
        pass

    def _popen(self, cmd, cwd=None):
        # Start process
        self.proc = Popen(
            cmd, stdin=PIPE, stdout=PIPE, stderr=PIPE, cwd=cwd)
        # Make sure to have non-blocking STDOUT and STDERR
        set_nonblocking(self.proc.stdout)
        set_nonblocking(self.proc.stderr)

    def _kill(self):
        # Get process
        proc = getattr(self, "proc", None)
        if proc is None:
            return
        # Kill it if still running
        if proc.poll() is None:
            try:
                proc.kill()
            except OSError:
                pass
        # Reap it
        try:
            proc.wait(timeout=5)
        except Exception:
            pass
        # Close the pipes so they don't leak
        for fp in (proc.stdin, proc.stdout, proc.stderr):
            try:
                fp.close()
            except Exception:
                pass

    def read_stderr(self):
        r"""Read remote process's current STDERR buffer

        :Call:
            >>> stderr = ssh.read_stderr()
        :Inputs:
            *ssh*: :class:`SSHBase`
                Persistent SSH subprocess
        :Outputs:
            *stderr*: ``None`` | :class:`str`
                STDERR buffer, if any
        :Versions:
            * 2022-12-19 ``@ddalle``: v1.0
            * 2023-08-11 ``@ddalle``: v2.0; os.read() to support Windows
        """
        # Attempt to read from STDERR
        try:
            stderr_bytes = os.read(self.proc.stderr.fileno(), READ_CHUNK)
        except OSError:
            # No STDOUT to read
            return None
        # Decode
        return self._decode(stderr_bytes)

    def read_stdout(self):
        r"""Read remote process's current STDOUT buffer

        :Call:
            >>> stdout = ssh.read_stdout()
        :Inputs:
            *ssh*: :class:`SSHBase`
                Persistent SSH subprocess
        :Outputs:
            *stderr*: ``None`` | :class:`str`
                STDERR buffer, if any
        :Versions:
            * 2022-12-19 ``@ddalle``: v1.0
            * 2023-08-11 ``@ddalle``: v2.0; os.read() to support Windows
        """
        # Attempt to read from STDOUT
        try:
            stdout_bytes = os.read(self.proc.stdout.fileno(), READ_CHUNK)
        except OSError:
            # No STDOUT to read
            return None
        # Decode
        return self._decode(stdout_bytes)

    def run(self, cmdstr: str):
        r"""Run a command on remote host

        The command does not need to end with a newline (``\\n``).

        :Call:
            >>> ssh.run(cmdstr)
        :Inputs:
            *ssh*: :class:`SSHBase`
                Persistent SSH subprocess
            *cmdstr*: :class:`str`
                Command to run
        :Raises:
            :class:`ShellutilsSSHError` if the process has exited
        :Versions:
            * 2022-12-19 ``@ddalle``: v1.0
            * 2026-12-18 ``@ddalle``: v1.1; raise ShellutilsSSHError
                instead of BrokenPipeError
        """
        # Send the command to STDIN
        self._write(cmdstr)
        # Log the command
        self.log.append(cmdstr)

    def _write(self, cmdstr: str):
        # Make sure process is alive before trying to write
        self._assert_alive("command '%s'" % cmdstr)
        # Send the command to STDIN, with newline to terminate it
        try:
            self.proc.stdin.write(cmdstr.encode(self.encoding) + b"\n")
            self.proc.stdin.flush()
        except OSError:
            # Broken pipe (Windows can give EINVAL instead of EPIPE)
            self._assert_alive("command '%s'" % cmdstr)
            # Process still alive but STDIN is broken; still unusable
            raise ShellutilsSSHError(
                "Lost connection to %s while sending command '%s'" %
                (self._genr8_procname(), cmdstr))

    def _decode(self, txt):
        if txt is None:
            # No current output
            return txt
        else:
            # Decode
            return txt.decode(self.encoding, errors="replace")

    def _read_all(self, fp) -> bytes:
        r"""Read all currently-available bytes from a pipe, w/o errors"""
        chunks = []
        while True:
            # Attempt to read
            try:
                chunk = os.read(fp.fileno(), READ_CHUNK)
            except (OSError, ValueError):
                # Nothing more to read (or not in non-blocking mode)
                break
            # Check for empty read (EOF)
            if not chunk:
                break
            # Save it
            chunks.append(chunk)
        return b"".join(chunks)

    def _drain_stderr(self):
        r"""Read all currently-buffered STDERR bytes, w/o errors"""
        # Read everything available
        stderr_bytes = self._read_all(self.proc.stderr)
        # Decode
        if not stderr_bytes:
            return ""
        return self._decode(stderr_bytes).strip()

    def _genr8_procname(self) -> str:
        # Identify the process
        host = getattr(self, "host", None)
        if host is None:
            return "local shell"
        else:
            return "host '%s'" % host

    def _assert_alive(self, what="command"):
        r"""Raise if the SSH/SFTP subprocess has exited

        This prevents the wait loops from spinning forever when the
        remote login fails (e.g., authentication error, unresolvable
        host, or missing SSH keys) or the connection drops. The STDERR
        of the dead process is included in the error message.

        :Call:
            >>> ssh._assert_alive(what="login")
        :Inputs:
            *ssh*: :class:`SSHBase`
                Persistent SSH subprocess
            *what*: :class:`str`
                Description of the operation being waited upon
        :Raises:
            :class:`ShellutilsSSHError` if the subprocess has exited
        """
        # Check for live process
        ierr = self.proc.poll()
        if ierr is None:
            return
        # Collect any error messages from the dead process
        stderr = self._drain_stderr()
        # Format the error message
        msg = "Connection to %s exited with code %i while waiting for %s" % (
            self._genr8_procname(), ierr, what)
        if stderr:
            # Keep only the last few lines of STDERR
            lines = [s for s in stderr.split("\n") if s.strip()]
            msg += "\n" + "\n".join(lines[-5:])
        raise ShellutilsSSHError(msg)


# Class to get a persistent SFTP process
class SFTP(SSHBase):
    r"""Interface to an SFTP process

    STDOUT and STDERR of the ``sftp`` process are drained into internal
    buffers each time a command is sent or polled for. Otherwise
    ``sftp``, which echoes each command to STDOUT, fills the pipe and
    stops responding after a few hundred commands.

    :Call:
        >>> sftp = SFTP(host, **kw)
    :Inputs:
        *host*: :class:`str`
            Name of remote host to log into
        *encoding*: {``"utf-8"``} | :class:`str`
            Text encoding choice
    :Outputs:
        *sftp*: :class:`SFTP`
            SFTP file transfer instance
    :Attributes:
        * :attr:`encoding`
        * :attr:`host`
        * :attr:`log`
        * :attr:`proc`
    """
   # --- Class attributes ---
    # Instance attribute list
    __slots__ = (
        "encoding",
        "host",
        "log",
        "proc",
        "_lcwd",
        "_rcwd",
        "_ok",
        "_pending",
        "_stdout",
        "_stderr",
        "_last_stdout",
    )

   # --- __dunder__ methods ---
    # Initialization method
    def __init__(self, host: str, **kw):
        r"""Initialization method"""
        #: :class:`str` -- Text encoding for this instance
        self.encoding = kw.get("encoding", DEFAULT_ENCODING)
        #: :class:`str` -- Name of remote host for this instance
        self.host = host
        #: :class:`list`\ [:class:`str`] --
        #: Log messages
        self.log = []
        # Local and remote working directories (for reconnect)
        self._lcwd = os.getcwd()
        self._rcwd = None
        # Whether or not the connection has ever worked
        self._ok = False
        # Whether or not a put/get has been sent but not confirmed
        self._pending = False
        # Buffers for STDOUT and STDERR
        self._stdout = b""
        self._stderr = b""
        self._last_stdout = b""
        #: :class:`subprocess.Popen` --
        #: Subprocess used to interface ``sftp`` executable
        self.proc = None
        self._start()

    def _start(self):
        # Start process (in tracked local working directory)
        self._popen(
            ["sftp", "-q"] + list(SSH_OPTS) + [self.host], cwd=self._lcwd)
        # Reset buffers
        self._stdout = b""
        self._stderr = b""
        self._pending = False

    def _restore(self):
        # Return to remote working directory
        if self._rcwd is not None:
            self._write("cd %s" % self._rcwd)

   # --- Copy files ---
    # Put a file
    def put(self, flocal: str, fremote=None):
        r"""Transfer a file from local host to remote

        :Call:
            >>> sftp.put(flocal, fremote=None)
        :Inputs:
            *sftp*: :class:`SFTP`
                SFTP file transfer instance
            *flocal*: :class:`str`
                Name of file on local host
            *fremote*: {``None``} | :class:`str`
                Name of destination file on remote host, default is
                ``os.path.basename(flocal)``
        """
        # SFTP uses forward slashes
        flocal = flocal.replace(os.sep, '/')
        # Format command to copy file
        if fremote is None:
            # Copy file to same name in PWD
            sftp_cmd = "put %s" % flocal
        else:
            # Explicit name for definition
            sftp_cmd = "put %s %s" % (flocal, fremote)
        # Execute command
        self.run(sftp_cmd)

    # Get a file
    def get(self, fremote: str, flocal=None):
        r"""Transfer a file from remote host to local

        :Call:
            >>> sftp.get(fremote, flocal=None)
        :Inputs:
            *sftp*: :class:`SFTP`
                SFTP file transfer instance
            *fremote*: :class:`str`
                Name of file on remote host
            *flocal*: {``None``} | :class:`str`
                Name of destination file on local host, default is
                ``os.path.basename(fremote)``
        """
        # Format command to copy file
        if flocal is None:
            # Copy file to same name in PWD
            sftp_cmd = "get %s" % fremote
        else:
            # Explicit name for definition
            # SFTP uses forward slashes
            flocal_sftp = flocal.replace(os.sep, '/')
            # Copy command
            sftp_cmd = "get %s %s" % (fremote, flocal_sftp)
        # Execute command
        self.run(sftp_cmd)

   # --- Basic control ---
    def run(self, cmdstr: str):
        r"""Send a command to SFTP

        If the connection has dropped (after having worked previously)
        and there are no unconfirmed transfers, log back in, restore
        working directories, and then run.

        :Call:
            >>> sftp.run(cmdstr)
        :Inputs:
            *sftp*: :class:`SFTP`
                SFTP file transfer instance
            *cmdstr*: :class:`str`
                Command to run
        :Versions:
            * 2026-12-18 ``@ddalle``: v1.0; drain pipes first
        """
        # Check for dropped connection
        if self._ok and not self._pending and self.proc.poll() is not None:
            # Reconnect; nothing would be lost, so this is safe
            _warn_reconnect(self.host, "process exited", 1)
            self.reconnect()
        # Clear out pipes so ``sftp`` never blocks writing to them
        self._pump()
        # Send the command
        SSHBase.run(self, cmdstr)
        # Transfers are unconfirmed until next sentinel
        if cmdstr.startswith(("put ", "get ")):
            self._pending = True

    # Wait until current put/get commands are done
    def wait(self):
        r"""Wait for any current commands to exit

        :Call:
            >>> errmsg = sftp.wait()
        :Inputs:
            *sftp*: :class:`SFTP`
                SFTP file transfer instance
        :Outputs:
            *errmsg*: :class:`str`
                Any STDERR from commands since last :func:`wait`
        :Raises:
            :class:`ShellutilsSSHError` if ``sftp`` exits
        :Versions:
            * 2022-12-19 ``@ddalle``: v1.0
            * 2026-12-18 ``@ddalle``: v2.0; drain STDOUT; return STDERR
        """
        # Queue a marker command
        self._send_sentinel()
        # Loop until it gets a response
        while True:
            # Check for response
            done, errmsg = self._poll_sentinel()
            if done:
                return errmsg
            # Sleep
            time.sleep(SLEEP_STDOUT)

    def _send_sentinel(self):
        # Use an invalid command, which gives a known STDERR message
        self.run("echo")

    def _poll_sentinel(self):
        # Read any new output
        self._pump()
        # Check if ``sftp`` got to the marker command
        i = self._stderr.find(_SFTP_SENTINEL)
        if i < 0:
            # Not yet; make sure ``sftp`` didn't die
            self._assert_alive("the SFTP session to be ready")
            return False, None
        # Anything before the marker is from earlier commands
        errmsg = self._decode(self._stderr[:i]).strip()
        # Keep anything after it (but not the rest of the line)
        j = self._stderr.find(b"\n", i)
        self._stderr = b"" if j < 0 else self._stderr[j + 1:]
        # Save STDOUT for any command that needs it, then reset
        self._last_stdout = self._stdout
        self._stdout = b""
        # Connection definitely works, and previous commands are done
        self._ok = True
        self._pending = False
        return True, errmsg

    def _pump(self):
        # Read any available STDOUT and STDERR into buffers
        if self.proc is None:
            return
        self._stdout = _trim_buffer(
            self._stdout + self._read_all(self.proc.stdout))
        self._stderr = _trim_buffer(
            self._stderr + self._read_all(self.proc.stderr))

    def read_stdout(self):
        r"""Read STDOUT of ``sftp`` that hasn't been claimed yet

        :Call:
            >>> stdout = sftp.read_stdout()
        :Inputs:
            *sftp*: :class:`SFTP`
                SFTP file transfer instance
        :Outputs:
            *stdout*: ``None`` | :class:`str`
                STDOUT buffer, if any
        """
        # Read new output
        self._pump()
        # Get buffer, then clear it
        txt, self._stdout = self._stdout, b""
        return self._decode(txt) if txt else None

   # --- Shell ---
    def getcwd_local(self) -> str:
        r"""Get current working directory for local side

        :Call:
            >>> cwd = sftp.getcwd_local()
        :Inputs:
            *sftp*: :class:`SFTP`
                SFTP file transfer instance
        :Outputs:
            *cwd*: :class:`str`
                Absolute path to current working directory
        """
        return self._query("lpwd", _LPWD_PREFIX)

    def getcwd_remote(self) -> str:
        r"""Get current working directory for remote side

        :Call:
            >>> cwd = sftp.getcwd_remote()
        :Inputs:
            *sftp*: :class:`SFTP`
                SFTP file transfer instance
        :Outputs:
            *cwd*: :class:`str`
                Absolute path to current working directory
        """
        return self._query("pwd", _PWD_PREFIX)

    def _query(self, cmd: str, prefix: str):
        # Make sure no file transfers are active
        self.wait()
        # Run command, then wait for it to finish
        self.run(cmd)
        self.wait()
        # Search its output for line w/ expected prefix
        txt = self._decode(self._last_stdout)
        for line in txt.replace("\r", "").split("\n"):
            if line.startswith(prefix):
                return line[len(prefix):]

    def cd_local(self, path: str):
        r"""Change working directory on local side

        :Call:
            >>> sftp.cd_local(path)
        :Inputs:
            *sftp*: :class:`SFTP`
                SFTP file transfer instance
            *path*: :class:`str`
                Folder (absolute or relative) to change to
        """
        # Run command to change local directory
        self.run("lcd %s" % path)
        # Track it so it can be restored after reconnect
        self._lcwd = os.path.normpath(os.path.join(self._lcwd, path))

    def cd_remote(self, path: str):
        r"""Change working directory on remote side

        :Call:
            >>> sftp.cd_remote(path)
        :Inputs:
            *sftp*: :class:`SFTP`
                SFTP file transfer instance
            *path*: :class:`str`
                Folder (absolute or relative) to change to
        """
        # Run command to change remote directory
        self.run("cd %s" % path)
        # Track it so it can be restored after reconnect
        self._rcwd = _join_remote(self._rcwd, path)

   # --- Basic command tools ---
    # Read STDOUT, waiting a while
    def wait_stdout(self):
        r"""Read current STDOUT, or wait until some appears

        :Call:
            >>> txt = sftp.wait_stdout()
        :Inputs:
            *sftp*: :class:`SFTP`
                SFTP file transfer instance
        :Outputs:
            *txt*: :class:`str` | ``None``
                Text read from STDOUT, if any
        """
        # Read stdout
        for _ in range(N_TIMEOUT):
            # Read current STDOUT
            txt = self.read_stdout()
            # Exit if nonempty
            if txt:
                return txt
            # No output (or EOF); make sure the process is still alive
            self._assert_alive("remote STDOUT")
            # Sleep before trying again
            time.sleep(SLEEP_STDOUT)


# Open an SSH termianl and leave it open
class SSH(SSHBase):
    r"""Class for persistent SSH subprocess

    This class opens :class:`subprocess.Popen` instance that logs into a
    remote host of your choosing and then waits for you to issue
    commands. It can also collect and return STDOUT and STDERR.

    :Call:
        >>> ssh = SSH(host, **kw)
    :Inputs:
        *host*: ``None`` | :class:`str`
            Name of server to login to using SSH (use local if ``None``)
        *executable*: {``"bash"``} | :class:`str`
            Executable to use on the remote host
        *encoding*: {``"utf-8"``} | :class:`str`
            Encoding for STDOUT, etc. bytes
    :Outputs:
        *ssh*: :class:`SSH`
            Persistent SSH subprocess
    :Attributes:
        * :attr:`encoding`
        * :attr:`executable`
        * :attr:`host`
        * :attr:`log`
        * :attr:`proc`
    """
   # --- Class attributes ---
    # Instance attribute list
    __slots__ = (
        "encoding",
        "executable",
        "host",
        "log",
        "proc",
        "_cwd",
        "_ok",
        "_stdout",
    )

   # --- __dunder__ methods ---
    # Initialization method
    def __init__(self, host=None, **kw):
        #: :class:`str` -- Encoding for this method
        self.encoding = kw.get("encoding", DEFAULT_ENCODING)
        #: :class:`str` -- Executable for remote process
        self.executable = kw.get("executable", "bash")
        #: :class:`str` | ``None`` --
        #: Name of remote host for this process; if ``None`` then local
        #: process
        self.host = host
        #: :class:`list`\ [:class:`str`] -- Log messages
        self.log = []
        # Initialize STDOUT container
        self._stdout = None
        # Working directory (for reconnect)
        self._cwd = None
        # Whether or not the connection has ever worked
        self._ok = False
        #: :class:`subprocess.Popen` --
        #: Subprocess interface for ``ssh`` for this instance
        self.proc = None
        self._start()

    def _start(self):
        # Form command depending on whether we have a *host* or not
        if self.host is None:
            # Local shell
            startcmd = [self.executable]
        else:
            # Remote
            startcmd = ["ssh", "-q"] + list(SSH_OPTS) + [
                self.host, self.executable]
        # Start it
        self._popen(startcmd)
        # Reset STDOUT container
        self._stdout = None

    def _restore(self):
        # Return to working directory
        if self._cwd is not None:
            self._write('cd "%s"' % self._cwd)

   # --- Interface commands ---
    def run(self, cmdstr: str):
        r"""Run a command on remote host

        If the connection has dropped (after having worked previously),
        log back in, restore working directory, and then run.

        :Call:
            >>> ssh.run(cmdstr)
        :Inputs:
            *ssh*: :class:`SSH`
                Persistent SSH subprocess
            *cmdstr*: :class:`str`
                Command to run
        :Versions:
            * 2026-12-18 ``@ddalle``: v1.0
        """
        # Check for dropped connection
        if self._ok and self.proc.poll() is not None:
            # Reconnect; command hasn't been sent yet, so this is safe
            _warn_reconnect(self.host, "process exited", 1)
            self.reconnect()
        # Send the command
        SSHBase.run(self, cmdstr)

    def communicate(self, cmd_str: str):
        r"""Run a command and collect return code, STDOUT, and STDERR

        If the connection drops, log back in and try again (up to
        *N_RECONNECT* times).

        :Call:
            >>> ierr, stdout, stderr = ssh.communicate(cmd_str)
        :Inputs:
            *ssh*: :class:`SSH`
                Persistent SSH subprocess
            *cmd_str*: :class:`str`
                Command to run on remote host
        :Outputs:
            *ierr*: :class:`int`
                Return code
            *stdout*: ``None`` | :class:`str`
                STDOUT from command, if any
            *stderr*: ``None`` | :class:`str`
                STDERR from command, if any
        :Versions:
            * 2022-12-19 ``@ddalle``: v1.0
            * 2026-12-18 ``@ddalle``: v1.1; reconnect if needed
        """
        for n in range(N_RECONNECT + 1):
            try:
                return self._communicate(cmd_str)
            except ShellutilsSSHError as err:
                # Give up if out of retries or never connected at all
                if n >= N_RECONNECT or not self._ok:
                    raise
                _warn_reconnect(self.host, err, n + 1)
                self.reconnect()

    def _communicate(self, cmd_str: str):
        r"""Run a command and collect return code, STDOUT, and STDERR

        :Call:
            >>> ierr, stdout, stderr = ssh.communicate(cmd_str)
        :Inputs:
            *ssh*: :class:`SSH`
                Persistent SSH subprocess
            *cmd_str*: :class:`str`
                Command to run on remote host
        :Outputs:
            *ierr*: :class:`int`
                Return code
            *stdout*: ``None`` | :class:`str`
                STDOUT from command, if any
            *stderr*: ``None`` | :class:`str`
                STDERR from command, if any
        :Versions:
            * 2022-12-19 ``@ddalle``: v1.0
        """
        # We need to use STDOUT, so wait for clean shell
        self.wait()
        # Clear STDERR
        self._drain_stderr()
        # Run test command
        self.run(cmd_str)
        # Echo last returncode to STDOUT
        self.run("echo $?")
        # Wait for this command
        self.wait()
        # Collect STDOUT and STDERR
        stdoutraw = self.read_stdout() or ""
        stderr = self._drain_stderr() or None
        # Split STDOUT into lines
        stdoutlines = stdoutraw.split("\n")
        # Remove last line if STDOUT ends with "\n" (usual case)
        if stdoutraw.endswith("\n"):
            stdoutlines.pop(-1)  # pragma no cover
        # Reassemble STDOUT from original lines
        if len(stdoutlines) == 1:
            # No STDOUT
            stdout = None
        else:
            # Reassemble
            stdout = "\n".join(stdoutlines[:-1])  # pragma no cover
        # Convert last line, the return code, to integer
        try:
            # Get result of 'echo $?'
            returncode = int(stdoutlines[-1])
        except ValueError:  # pragma no cover
            # Probably 'echo $?' didn't run due to earlier failure?
            returncode = -1
        # Output
        return returncode, stdout, stderr

    def call(self, cmdstr: str):
        r"""Run a command and collect return code

        :Call:
            >>> ierr = ssh.call(cmd_str)
        :Inputs:
            *ssh*: :class:`SSH`
                Persistent SSH subprocess
            *cmdstr*: :class:`str`
                Command to run on remote host
        :Outputs:
            *ierr*: :class:`int`
                Return code
        :Versions:
            * 2022-12-19 ``@ddalle``: v1.0
        """
        # Do the full communicate() command
        returncode, _, _ = self.communicate(cmdstr)
        # Just return the returncode
        return returncode

   # --- Folder control ---
    def assert_isdir(self, fdir: str):
        r"""Assert that a folder exists on remote host

        :Call:
            >>> ssh.assert_isdir(fdir)
        :Inputs:
            *ssh*: :class:`SSH`
                Persistent SSH subprocess
            *fdir*: :class:`str`
                Name of prospective folder to test
        :Raises:
            :class:`ShellutilsFileNotFoundError` if *fdir* is not a dir
        :Versions:
            * 2022-12-19 ``@ddalle``: v1.0
        """
        # Check if folder exists first (also does *fdir* check)
        if not self.isdir(fdir):
            raise ShellutilsFileNotFoundError(
                f'No folder "{fdir}" {self._genr8_hostmsg()}')

    def chdir(self, wd: str):
        r"""Change the current working directory on the remote host

        :Call:
            >>> ssh.chdir(wd)
        :Inputs:
            *ssh*: :class:`SSH`
                Persistent SSH subprocess
        :Versions:
            * 2022-12-19 ``@ddalle``: v1.0
        """
        # Check if folder exists
        self.assert_isdir(wd)
        # Run the command
        self.run('cd "%s"' % wd)
        # Track it so it can be restored after reconnect
        self._cwd = _join_remote(self._cwd, wd)

    def getcwd(self) -> str:
        r"""Get current working directory

        :Call:
            >>> cwd = ssh.getcwd()
        :Inputs:
            *ssh*: :class:`SSH`
                Persistent SSH subprocess
        :Outputs:
            *cwd*: :class:`str`
                Working directory on remote host
        :Versions:
            * 2022-12-19 ``@ddalle``: v1.0
        """
        # Wait for any other commands to terminate
        self.wait()
        # Run "pwd" command
        self.run("pwd")
        # Get STDOUT
        return self.wait_stdout().rstrip("\n")

    def isdir(self, fdir: str) -> bool:
        r"""Test if remote folder *fdir* exists

        :Call:
            >>> q = ssh.isdir(fdir)
        :Inputs:
            *ssh*: :class:`SSH`
                Persistent SSH subprocess
            *fdir*: :class:`str`
                Name of prospective folder to test
        :Outputs:
            *q*: ``True`` | ``False``
                Whether or not *fdir* is a folder on remote host
        :Versions:
            * 2022-12-19 ``@ddalle``: v1.0
        """
        # Check for invalid folder names
        validate_dirname(fdir)
        # Run test command and use returncode
        returncode = self.call('test -d "%s"' % fdir)
        # If the folder exists, the returncode is ``0``
        return returncode == 0

    def listdir(self, fdir=".") -> list:
        r"""List contents of a folder

        :Call:
            >>> fnames = ssh.listdir(fdir=".")
        :Inputs:
            *ssh*: :class:`SSH`
                Persistent SSH subprocess
            *fdir*: {``"."``} | :class:`str`
                Name of prospective folder to test
        :Outputs:
            *fnames*: :class:`list`\ [:class:`str`]
                List of files, folders, and links in *fdir*
        :Versions:
            * 2022-12-19 ``@ddalle``: v1.0
        """
        # Check if folder exists first (also does *fdir* check)
        self.assert_isdir(fdir)
        # Run basic "ls" command
        self.run('ls "%s"' % fdir)
        # Get output
        stdout = self.wait_stdout()
        # Split lines
        return stdout.rstrip("\n").split("\n")

    def mkdir(self, fdir: str):
        r"""Create new folder

        :Call:
            >>> ssh.mkdir(fdir)
        :Inputs:
            *ssh*: :class:`SSH`
                Persistent SSH subprocess
            *fdir*: {``"."``} | :class:`str`
                Name of prospective folder to test
        :Versions:
            * 2022-12-19 ``@ddalle``: v1.0
        """
        # Split path
        froot, fbase = posixpath.split(fdir)
        # Check if *froot* exists
        if froot:
            self.assert_isdir(froot)
        # Make sure *fbase* does *not* exist
        if self.isdir(fbase) or self.isfile(fbase):
            raise ShellutilsFileExistsError(
                "Folder '%s' already exists" % fdir)
        # Create folder
        self.run('mkdir "%s"' % fdir)

    def _genr8_hostmsg(self):
        # Check for local host
        if self.host is None:
            # Use name of local machine
            return f'on local host "{socket.gethostname()}"'
        else:
            # Use name of host
            return f'on remote host "{self.host}"'

   # --- File data ---
    def assert_isfile(self, fname: str):
        r"""Assert that a file exists on remote host

        :Call:
            >>> ssh.assert_isfile(fdir)
        :Inputs:
            *ssh*: :class:`SSH`
                Persistent SSH subprocess
            *fname*: :class:`str`
                Name of prospective file to test
        :Raises:
            :class:`ShellutilsFileNotFoundError` if *fname* is not file
        :Versions:
            * 2022-12-19 ``@ddalle``: v1.0
        """
        # Check if folder exists first (also does *fdir* check)
        if not self.isfile(fname):
            raise ShellutilsFileNotFoundError(
                f'No file "{fname}" {self._genr8_hostmsg()}')

    def getmtime(self, fname: str) -> int:
        r"""Get modification time of remote file

        :Call:
            >>> mtime = ssh.getmtime(fname)
        :Inputs:
            *ssh*: :class:`SSH`
                Persistent SSH subprocess
            *fname*: :class:`str`
                Name of file on remote host
        :Outputs:
            *fsize*: :class:`int`
                Size of file in bytes
        :Versions:
            * 2024-04-23 ``@ddalle``: v1.0
        """
        # Validate file name
        self.assert_isfile(fname)
        # Run ``stat``
        self.run('stat --printf "%%Y\n" "%s"' % fname)
        # Get STDOUT
        return int(self.wait_stdout().strip())

    def getsize(self, fname: str) -> int:
        r"""Get size of remote file

        :Call:
            >>> fsize = ssh.getsize(fname)
        :Inputs:
            *ssh*: :class:`SSH`
                Persistent SSH subprocess
            *fname*: :class:`str`
                Name of file on remote host
        :Outputs:
            *fsize*: :class:`int`
                Size of file in bytes
        :Versions:
            * 2022-12-19 ``@ddalle``: v1.0
        """
        # Validate file name
        self.assert_isfile(fname)
        # Run ``stat``
        self.run('stat --printf "%%s\n" "%s"' % fname)
        # Get STDOUT
        return int(self.wait_stdout().strip())

    def isfile(self, fname: str) -> bool:
        r"""Test if remote file *fname* exists and is a file

        :Call:
            >>> q = ssh.isfile(fname)
        :Inputs:
            *ssh*: :class:`SSH`
                Persistent SSH subprocess
            *fname*: :class:`str`
                Name of prospective folder to test
        :Outputs:
            *q*: ``True`` | ``False``
                Whether or not *fname* is a file on remote host
        :Versions:
            * 2022-12-19 ``@ddalle``: v1.0
        """
        # Check for invalid folder names
        validate_absfilename(fname)
        # Run test command and use returncode
        returncode = self.call('test -f "%s"' % fname)
        # If the folder exists, the returncode is ``0``
        return returncode == 0

    def remove(self, fname: str):
        r"""Remove a file or link

        :Call:
            >>> ssh.remove(fname)
        :Inputs:
            *ssh*: :class:`SSH`
                Persistent SSH subprocess
            *fname*: :class:`str`
                Name of prospective folder to test
        :Versions:
            * 2022-12-19 ``@ddalle``: v1.0
        """
        # Check if file exists
        if self.isdir(fname):
            # Cannot remove a folder
            raise ShellutilsIsADirectoryError(
                "Is a directory: '%s'" % fname)
        elif self.isfile(fname):
            # Remove it
            self.run('rm "%s"' % fname)
        else:
            # No file to delete
            raise ShellutilsFileNotFoundError(
                "No file to delete: '%s'" % fname)

    def newfile(self, fname: str):
        r"""Create an empty file w/ correct ACLs based on parent folder

        The purpose of this command is to create an empty file with the
        correct name but obeying the default ACLs of the parent folder.
        SFTP does not upload files with the correct access control
        lists, so this file creates a new file using ``touch``. When the
        empty file already exists, SFTP does not change the ACLs, so the
        result is a file with the expected permissions. If the file
        already exists, this function deletes it.

        :Call:
            >>> ssh.newfile(fname)
        :Inputs:
            *ssh*: :class:`SSH`
                Persistent SSH subprocess
            *fname*: :class:`str`
                Name of prospective folder to test
        :Versions:
            * 2022-12-19 ``@ddalle``: v1.0
        """
        # Check if file exists
        if self.isdir(fname):
            # Cannot remove a folder
            raise ShellutilsIsADirectoryError(
                "Is a directory: '%s'" % fname)
        elif self.isfile(fname):
            # Remove it
            self.run('rm "%s"' % fname)
        # Now create it with correct permissions from ACLs
        self.run('touch "%s"' % fname)

    def touch(self, fname: str):
        r"""Create empty file or update modification time

        :Call:
            >>> ssh.touch(fname)
        :Inputs:
            *ssh*: :class:`SSH`
                Persistent SSH subprocess
            *fname*: :class:`str`
                Name of prospective folder to test
        :Versions:
            * 2022-12-19 ``@ddalle``: v1.0
        """
        # Split path into dir and basename
        fdir, fbase = posixpath.split(fname)
        # Check for folder
        if fdir:
            self.assert_isdir(fdir)
        # Validate file name
        validate_filename(fbase)
        # Run touch command
        self.run('touch "%s"' % fname)

   # --- Basic control ---
    # Wait until current put/get commands are done
    def wait(self, timeout=None, dt=SLEEP_STDOUT):
        r"""Wait for any running commands to terminate

        The method for this is to echo a random string and wait for it
        to show up in STDOUT. The random string is then removed from the
        STDOUT buffer so that other methods can access the intended
        STDOUT text.

        :Call:
            >>> ierr = ssh.wait()
        :Inputs:
            *ssh*: :class:`SSH`
                Persistent SSH subprocess
            *timeout*: {``None``} | :class:`float` | :class:`int`
                Maximum seconds to wait, unlimited if ``None``
            *dt*: {``0.02``} | :class:`float`
                Seconds to wait between polls
        :Outputs:
            *ierr*: ``0`` | ``1`` | ``2``
                Status indicator:

                * ``0``: success
                * ``1``: wait() call timed out
                * ``2``: keyboard interrupt
        :Versions:
            * 2022-12-19 ``@ddalle``: v1.0
        """
        # Allow for keyboard interrupt
        try:
            return self._wait(timeout, dt)
        except KeyboardInterrupt:  # pragma no cover
            # Manually interrupted
            return 2

    def _wait(self, timeout=None, dt=SLEEP_STDOUT):
        # Generate random string
        # Use "base64" encoding to convert 32 random bytes to string
        rand_str = base64.b64encode(os.urandom(32)).decode("ascii")
        # Echo it
        self.echo(rand_str)
        # Reset STDOUT holder
        self._stdout = None
        # Initial time
        tic = time.time()
        # Read stdout
        while (timeout is None) or (time.time() - tic < timeout):
            # Read current STDOUT
            txt = self._read_stdout()
            # Exit if not None
            if txt is not None:
                # Get last line
                lines = txt.rstrip("\n").split("\n")
                # Check value
                if lines[-1] == rand_str:
                    # Success! Got random string back; shell is ready
                    # Save any other STDOUT we got
                    self._save_stdout("\n".join(lines[:-1]))
                    # Connection definitely works
                    self._ok = True
                    # Success!
                    return 0
                else:
                    # Save any other STDOUT we got
                    self._save_stdout(txt)
            # Check for EOF (empty read) or no output; if the process has
            # died, the wait would otherwise spin forever
            if not txt:
                self._assert_alive("the remote shell to be ready")
            # Sleep before trying again
            time.sleep(dt)
        # Otherwise failed to get output back
        return 1  # pragma no cover

    def echo(self, msg: str):
        r"""Echo text to STDOUT on remote host

        :Call:
            >>> ssh.echo(msg)
        :Inputs:
            *ssh*: :class:`SSH`
                Persistent SSH subprocess
            *msg*: :class:`str`
                Text to echo
        :Versions:
            * 2022-12-19 ``@ddalle``: v1.0
        """
        # Check executable
        if self.executable == "bash":
            self._echo_bash(msg)

    def _echo_bash(self, msg: str):
        self.run("echo '%s'" % msg)

   # --- Basic command tools ---
    # Read STDOUT, waiting a while
    def wait_stdout(self, timeout=None, dt=SLEEP_STDOUT):
        r"""Capture STDOUT, but wait for any running process to finish

        :Call:
            >>> stdout = ssh.wait_stdout(timeout=None, dt=0.02)
        :Inputs:
            *ssh*: :class:`SSH`
                Persistent SSH subprocess
            *timeout*: {``None``} | :class:`float` | :class:`int`
                Maximum seconds to wait, unlimited if ``None``
            *dt*: {``0.02``} | :class:`float`
                Seconds to wait between polls
        :Outputs:
            *stdout*: :class:`str`
                STDOUT but waiting until it's nonempty
        :Versions:
            * 2022-12-19 ``@ddalle``: v1.0
        """
        # Initial time
        tic = time.time()
        # Initial text
        msg = None
        # Read stdout
        while (timeout is None) or (time.time() - tic < timeout):
            # Read current STDOUT
            txt = self.read_stdout()
            # Check if anything was read (this time)
            if txt is None and msg is not None:
                # Read something previously but not this time
                return msg
            if txt is not None:
                # Check if we had a previous read
                if msg is None:
                    # First read
                    msg = txt
                else:
                    # Append to previous read
                    msg += txt  # pragma no cover
            elif not txt and msg is None:
                # Empty read (EOF) with nothing collected; process may be dead
                self._assert_alive("remote STDOUT")
            # Sleep before trying again
            time.sleep(dt)

    def read_stdout(self):
        r"""Read remote process's current STDOUT buffer

        :Call:
            >>> stdout = ssh.read_stdout()
        :Inputs:
            *ssh*: :class:`SSH`
                Persistent SSH subprocess
        :Outputs:
            *stdout*: ``None`` | :class:`str`
                STDOUT buffer, if any
        :Versions:
            * 2022-12-19 ``@ddalle``: v1.0
            * 2023-08-11 ``@ddalle``: v2.0; os.read() to support Windows
        """
        # Check for existing STDOUT buffer
        if self._stdout:
            # Transfer buffer
            msg = self._stdout
            # Reset
            self._stdout = None
            # Output
            return msg
        # Otherwise reread
        return self._read_stdout()

    def _read_stdout(self):
        # Attempt to read from STDOUT
        try:
            stdout_bytes = os.read(self.proc.stdout.fileno(), READ_CHUNK)
        except OSError:
            # No STDOUT to read
            return None
        # Decode
        return self._decode(stdout_bytes)

    def _save_stdout(self, txt):
        # Don't save empty text
        if not txt:
            return
        # Check if any current buffer
        if self._stdout is None:
            # Start new buffer
            self._stdout = txt
        else:
            # Append to buffer
            self._stdout = self._stdout + txt  # pragma no cover


# Open a subprocess shell and leave it open
class Shell(SSH):
    r"""Class for persistent local subprocess

    This class opens :class:`subprocess.Popen` instance that starts a
    shell process (usually BASH) on your local host and then waits for
    you to issue commands. It can also collect and return STDOUT and
    STDERR.

    :Call:
        >>> shell = Shell(**kw)
    :Inputs:
        *host*: :class:`str`
            Name of server to login to using SSH
        *executable*: {``"bash"``} | :class:`str`
            Executable to use on the remote host
        *encoding*: {``"utf-8"``} | :class:`str`
            Encoding for STDOUT, etc. bytes
    :Outputs:
        *shell*: :class:`Shell`
            Persistent local subprocess
    :Attributes:
        * :attr:`encoding`
        * :attr:`executable`
        * :attr:`host`
        * :attr:`log`
        * :attr:`proc`
    """
   # --- __dunder__ methods ---
    # Initialization method
    def __init__(self, **kw):
        SSH.__init__(self, None, **kw)


# Call a command and capture output
def check_o(cmd, **kw):
    r"""Run a system command and capture STDOUT

    :Call:
        >>> out, err = check_o(cmd, **kw)
    :Inputs:
        *cmd*: :class:`list`\ [:class:`str`]
            System command to run, broken into parts as for
            :func:`subprocess.call`
        *stdout*: ``None`` | {*PIPE*} | :class:`file`
            Destination for standard output
        *stderr*: {``None``} | *PIPE* | :class:`file`
            Destination for standard error messages
        *encoding*: {``"utf-8"``} | :class:`str`
            Name of encoding to use for converting strings to bytes
        *host*: {``None``} | :class:`str`
            Name of remote host (if not ``None``) on which to run
        *cwd*: {``os.getcwd()``} | :class:`str`
            Folder in which to run command
        *executable*: {``"sh"``} | :class:`str`
            Name of shell to use if on remote host
    :Outputs:
        *out*: :class:`str`
            Captured STDOUT decoded as a :class:`str`
        *err*: ``None`` | :class:`str`
            Captured STDERR if *stdout* is *subprocess.PIPE*
    :Versions:
        * 2020-12-24 ``@ddalle``: v1.0
    """
    # Default STDOUT
    kw.setdefault("stdout", PIPE)
    # Call basis command
    stdout, stderr, ierr = _call(cmd, **kw)
    # Check for errors
    if ierr:
        raise SystemError(
            "Return code '%i' while calling `%s`" %
            (ierr, " ".join(cmd)))
    # Output
    return stdout, stderr


# Call a command without default captures
def call(cmd, **kw):
    r"""Run a system command and ignore STDOUT and STDERR

    Setting *stdout* and/or *stderr* to *PIPE* will suppress them.
    Setting them to ``None`` (the default) will cause them to display
    normally and not be captured.

    :Call:
        >>> ierr = call(cmd, **kw)
    :Inputs:
        *cmd*: :class:`list`\ [:class:`str`]
            System command to run, broken into parts as for
            :func:`subprocess.call`
        *stdout*: {``None``} | *PIPE* | :class:`file`
            Destination for standard output
        *stderr*: {``None``} | *PIPE* | :class:`file`
            Destination for standard error messages
        *encoding*: {``"utf-8"``} | :class:`str`
            Name of encoding to use for converting strings to bytes
        *host*: {``None``} | :class:`str`
            Name of remote host (if not ``None``) on which to run
        *cwd*: {``os.getcwd()``} | :class:`str`
            Folder in which to run command
        *executable*: {``"sh"``} | :class:`str`
            Name of shell to use if on remote host
    :Outputs:
        *ierr*: :class:`int`
            Return code from executing command
    :Versions:
        * 2020-12-24 ``@ddalle``: v1.0
    """
    # Call basis command
    _, _, ierr = _call(cmd, **kw)
    # Only return return code
    return ierr


# Call a command and capture output
def call_oe(cmd, **kw):
    r"""Run a system command and capture STDOUT

    :Call:
        >>> out, err, ierr = call_oe(cmd, **kw)
    :Inputs:
        *cmd*: :class:`list`\ [:class:`str`]
            System command to run, broken into parts as for
            :func:`subprocess.call`
        *stdout*: ``None`` | {*PIPE*} | :class:`file`
            Destination for standard output
        *stderr*: ``None`` | {*PIPE*} | :class:`file`
            Destination for standard error messages
        *encoding*: {``"utf-8"``} | :class:`str`
            Name of encoding to use for converting strings to bytes
        *host*: {``None``} | :class:`str`
            Name of remote host (if not ``None``) on which to run
        *cwd*: {``os.getcwd()``} | :class:`str`
            Folder in which to run command
        *executable*: {``"sh"``} | :class:`str`
            Name of shell to use if on remote host
    :Outputs:
        *out*: :class:`str`
            Captured STDOUT decoded as a :class:`str`
        *err*: ``None`` | :class:`str`
            Captured STDERR if *stdout* is *subprocess.PIPE*
        *ierr*: :class:`int`
            Return code from executing command
    :Versions:
        * 2021-07-19 ``@ddalle``: v1.0
    """
    # Default STDOUT
    kw.setdefault("stdout", PIPE)
    kw.setdefault("stderr", PIPE)
    # Call basis command
    return _call(cmd, **kw)


# Call a command and capture output
def call_o(cmd, **kw):
    r"""Run a system command and capture STDOUT

    :Call:
        >>> out, err, ierr = call_o(cmd, **kw)
    :Inputs:
        *cmd*: :class:`list`\ [:class:`str`]
            System command to run, broken into parts as for
            :func:`subprocess.call`
        *stdout*: ``None`` | {*PIPE*} | :class:`file`
            Destination for standard output
        *stderr*: {``None``} | *PIPE* | :class:`file`
            Destination for standard error messages
        *encoding*: {``"utf-8"``} | :class:`str`
            Name of encoding to use for converting strings to bytes
        *host*: {``None``} | :class:`str`
            Name of remote host (if not ``None``) on which to run
        *cwd*: {``os.getcwd()``} | :class:`str`
            Folder in which to run command
        *executable*: {``"sh"``} | :class:`str`
            Name of shell to use if on remote host
    :Outputs:
        *out*: :class:`str`
            Captured STDOUT decoded as a :class:`str`
        *err*: ``None`` | :class:`str`
            Captured STDERR if *stdout* is *subprocess.PIPE*
        *ierr*: :class:`int`
            Return code from executing command
    :Versions:
        * 2020-12-24 ``@ddalle``: v1.0
    """
    # Default STDOUT
    kw.setdefault("stdout", PIPE)
    # Call basis command
    return _call(cmd, **kw)


# Call a command and suppress STDOUT and STDERR
def call_q(cmd, **kw):
    r"""Run a system command, suppressing STDOUT and STDERR

    :Call:
        >>> ierr = call_q(cmd, **kw)
    :Inputs:
        *cmd*: :class:`list`\ [:class:`str`]
            System command to run, broken into parts as for
            :func:`subprocess.call`
        *stdout*: ``None`` | {*PIPE*} | :class:`file`
            Destination for standard output
        *stderr*: ``None`` | {*PIPE*} | :class:`file`
            Destination for standard error messages
        *encoding*: {``"utf-8"``} | :class:`str`
            Name of encoding to use for converting strings to bytes
        *host*: {``None``} | :class:`str`
            Name of remote host (if not ``None``) on which to run
        *cwd*: {``os.getcwd()``} | :class:`str`
            Folder in which to run command
        *executable*: {``"sh"``} | :class:`str`
            Name of shell to use if on remote host
    :Outputs:
        *ierr*: :class:`int`
            Return code from executing command
    :Versions:
        * 2020-12-24 ``@ddalle``: v1.0
    """
    # Hide STDOUT and STDERR
    kw.setdefault("stdout", PIPE)
    kw.setdefault("stderr", PIPE)
    # Call basis command
    _, _, ierr = _call(cmd, **kw)
    # Only return return code
    return ierr


# Call a command
def _call(cmd, **kw):
    r"""Generic system interface

    This command can either capture STDOUT [and/or STDERR], print it
    to the terminal, or pipe it to a file.  It more or less
    encapsulates the capabilities of

        * :func:`subprocess.call` and
        * :func:`subprocess.check_output`

    although it works by using :class:`subprocess.Popen` directly.

    :Call:
        >>> out, err, ierr = _call(cmd, **kw)
    :Inputs:
        *cmd*: :class:`list`\ [:class:`str`]
            System command to run, broken into parts as for
            :func:`subprocess.call`
        *stdout*: {``None``} | *PIPE* | :class:`file`
            Destination for standard output
        *stderr*: {``None``} | *PIPE* | :class:`file`
            Destination for standard error messages
        *encoding*: {``"utf-8"``} | :class:`str`
            Name of encoding to use for converting strings to bytes
        *host*: {``None``} | :class:`str`
            Name of remote host (if not ``None``) on which to run
        *cwd*: {``None``} | :class:`str`
            Folder in which to run command
        *executable*: {``"sh"``} | :class:`str`
            Name of shell to use if on remote host
    :Outputs:
        *out*: ``None`` | :class:`str`
            Captured STDOUT if *stdout* is *subprocess.PIPE*
        *err*: ``None`` | :class:`str`
            Captured STDERR if *stdout* is *subprocess.PIPE*
        *ierr*: :class:`int`
            Return code from executing command
    :Versions:
        * 2020-12-24 ``@ddalle``: v1.0
        * 2021-01-27 ``@ddalle``: v1.1; fix default cwd w/ host
    """
    # Process keyword args
    cwd = kw.get("cwd")
    stdout = kw.get("stdout")
    stderr = kw.get("stderr")
    encoding = kw.get("encoding", DEFAULT_ENCODING)
    host = kw.get("host")
    executable = kw.get("executable", "sh")
    # Check if remote
    if host:
        # Create a process
        proc = Popen(
            ["ssh", "-q", host, executable],
            stdin=PIPE, stdout=stdout, stderr=stderr)
        # Go to the folder
        if cwd is not None:
            proc.stdin.write(("cd %s\n" % cwd).encode(encoding))
        # Write the command
        proc.stdin.write(" ".join(cmd).encode(encoding))
        # Send commands
        proc.stdin.flush()
    else:
        # Create process
        proc = Popen(
            cmd, stdin=PIPE, cwd=cwd, stdout=stdout, stderr=stderr)
    # Get the results
    stdout, stderr = proc.communicate()
    # Decode output
    if isinstance(stdout, bytes):
        stdout = stdout.decode(encoding)
    if isinstance(stderr, bytes):
        stderr = stderr.decode(encoding)
    # Output
    return stdout, stderr, proc.returncode


# Validate an absolute file name
def validate_absfilename(fname: str, sep='/'):
    r"""Check if a file name is valid, allowing for folder names

    This version only disallows punctuation characters that cause
    problems on at least one common file system. Single quotes and
    foreign language characters are allowed.

    It also restricts the file name length to 255 characters, even
    though this is not strictly speaking a hard limit on Windows
    systems.

    :Call:
        >>> validate_absfilename(fname, sep='/')
    :Inputs:
        *fname*: :class:`str`
            Name of file
        *sep*: {``'/'``} | ``"\"``
            Path separator
    :Versions:
        * 2022-12-19 ``@ddalle``: v1.0
        * 2023-10-25 ``@ddalle``: v1.1; add *sep*
    """
    # Get base file name
    fbase = fname.split(sep)[-1]
    # Check base name
    validate_filename(fbase)
    # Search through characters of *fname*
    _check_str_denylist(fname, _DIRNAME_CHAR_DENYLIST, "file name")


# Validate a folder name
def validate_dirname(fdir: str, sep='/'):
    r"""Check if a folder name is valid

    This version only disallows punctuation characters that cause
    problems on at least one common file system. Single quotes and
    foreign language characters are allowed.

    It also restricts the file name length to 255 characters, even
    though this is not strictly speaking a hard limit on Windows
    systems.

    :Call:
        >>> validate_dirname(fdir, sep='/')
    :Inputs:
        *fdir*: :class:`str`
            Name of file
    :Versions:
        * 2022-12-19 ``@ddalle``: v1.0
        * 2023-10-25 ``@ddalle``: v1.1; add *sep*
    """
    # Get base file name
    fbase = fdir.split(sep)[-1]
    # Check base name
    _check_str_denylist(fbase, _FILENAME_CHAR_DENYLIST, "folder name")
    # Check length
    _check_fname_len(fbase)
    # On windows, files cannot end with "."
    if fbase.endswith(".") and fbase not in (".", ".."):
        raise ShellutilsFilenameError(
            "File name '%s' cannot end with '.' on Windows" % fbase)
    # Search through characters of *fname*
    _check_str_denylist(fdir, _DIRNAME_CHAR_DENYLIST, "folder name")


# Validate a file name
def validate_filename(fname: str):
    r"""Check if a file name is valid

    This version only disallows punctuation characters that cause
    problems on at least one common file system. Single quotes and
    foreign language characters are allowed.

    It also restricts the file name length to 255 characters, even
    though this is not strictly speaking a hard limit on Windows
    systems.

    :Call:
        >>> validate_filename(fname)
    :Inputs:
        *fname*: :class:`str`
            Name of file
    :Versions:
        * 2022-12-19 ``@ddalle``: v1.0
    """
    # Check length
    _check_fname_len(fname)
    # Search through characters of *fname*
    _check_str_denylist(fname, _FILENAME_CHAR_DENYLIST, "file name")
    # On windows, files cannot end with "."
    if fname.endswith("."):
        raise ShellutilsFilenameError(
            "File name '%s' cannot end with '.' on Windows" % fname)


# Validate a glob pattern
def validate_globname(pattern: str):
    r"""Check if a glob pattern is valid

    This version only disallows punctuation characters that cause
    problems on at least one common file system. Single quotes and
    foreign language characters are allowed.

    It also restricts the file name length to 255 characters, even
    though this is not strictly speaking a hard limit on Windows
    systems.

    :Call:
        >>> validate_globname(pattern)
    :Inputs:
        *fname*: :class:`str`
            Name of file
    :Versions:
        * 2022-12-19 ``@ddalle``: v1.0
    """
    # Search through characters of *fname*
    _check_str_denylist(pattern, _GLOBNAME_CHAR_DENYLIST, "wildcard pattern")


# Identify local vs remote
def identify_host(where=None):
    r"""Identify possible remote host/local path breakdown

    :Call:
        >>> host, path = identify_host(where)
    :Inputs:
        *where*: {``None``} | :class:`str`
            Local path like ``"/home/user"`` or remote path like
            ``"pfe://home"``
    :Outputs:
        *host*: ``None`` | :class:`str`
            Remote host nae preceding ``:`` if any
        *path*: :class:`str`
            Path on *host*; matches *where* if no host
    :Versions:
        * 2022-03-06 ``@ddalle``: v1.0
    """
    # Default to current location
    if where is None:
        return None, os.getcwd()
    # Check against ssh://{host}/{path} pattern
    match = REGEX_HOST1.match(where)
    # Check for amatch
    if match:
        return match.group("host"), match.group("path")
    # Check against pattern (guaranteed to match)
    match = REGEX_HOST2.match(where)
    # Return groups
    return match.group("host"), match.group("path")


# Check string against a denylist
def _check_str_denylist(fname: str, denylist: frozenset, title: str):
    # Loop through characters of string
    for j, c in enumerate(fname):
        # Check if character is denied
        if j == 1 and c == ":":
            # Allow paths like "C:\Users"
            pass
        elif c == "\\" and os.name == "nt":
            # Allow backslash as a path separator on Windows
            pass
        elif c in denylist:
            # Create error message
            msg = 'Character "%%s" is not allowed in %s "%%s"' % title
            # Raise exception
            raise ShellutilsFilenameError(msg % (c, fname))


# Check file name length
def _check_fname_len(fname: str):
    # Check length
    if len(fname) > _FILENAME_MAXCHARS:
        raise ShellutilsFilenameError(
            "File name with %i characters is not allowed (max %i)"
            % (len(fname), _FILENAME_MAXCHARS))
