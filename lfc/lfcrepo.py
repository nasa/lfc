r"""
``lfcrepo``: Interface to git repos with large-file control
==================================================================

This module provides the :class:`LFCRepo`, which provides tools for
interacting with Git repositories. This includes actions to hash, store,
and transfer large files tracked with ``lfc``.
"""

# Standard library
import fnmatch
import glob
import hashlib
import mmap
import os
import posixpath
import re
import shutil
import socket
import stat
import sys
import time
from configparser import ConfigParser
from typing import Optional

# Third-party
import yaml

# Local imports
from .lfcerror import LFCCheckoutError, LFCValueError
from ._vendor.gitutils._vendor import shellutils
from ._vendor.gitutils.giterror import (
    GitutilsFileNotFoundError,
    GitutilsKeyError,
    GitutilsValueError,
    assert_isinstance,
    assert_isfile,
    trunc8_fname)
from ._vendor.gitutils.gitrepo import (
    GitRepo,
    run_gitdir
)


# Regular expression for LFC remote section names
REGEX_LFC_REMOTE_SECTION = re.compile('\'remote "(?P<name>\\w+)"\'')

# Error codes
IERR_OK = 0
IERR_FILE_NOT_FOUND = 128
IERR_TRANSFER = 129

# Cutoff for using memory map
KB = 1024
MB = KB*KB
GB = MB*KB
LARGE_FILE = GB


# Create new class
class LFCRepo(GitRepo):
    r"""LFC interface to individual repositories

    :Call:
        >>> repo = LFCRepo(where=None)
    :Inputs:
        *where*: {``None``} | :class:`str`
            Location of repo (``None`` -> ``os.getcwd()``)
    """
   # --- Class attributes ---
    # Class attributes
    __slots__ = (
        "bare",
        "gitdir",
        "lfc_config",
        "lfc_portals",
        "_t_lfc_config")

   # --- __dunder__ ---
    def __init__(self, where=None):
        # Parent initializtion
        GitRepo.__init__(self, where)
        # Initialize other slots
        self.lfc_config = None
        self.lfc_portals = {}
        self._t_lfc_config = None

   # --- SSH portal interface ---
    def make_lfc_portal(self, remote=None) -> shellutils.SSHPortal:
        r"""Open SSH/SFTP portal for large files

        :Call:
            >>> portal = repo.make_lfc_portal(slot="lfc_portal")
        :Inputs:
            *repo*: :class:`GitRepo`
                Interface to git repository
            *remote*: {``None``} | :class:`str`
                Name of remote, or default
        :Outputs:
            *portal*: ``None`` | :class:`shellutils.SSHPortal`
                Persistent file transfer portal
        :Versions:
            * 2022-12-20 ``@ddalle``: v1.0
            * 2023-10-26 ``@ddalle``: v1.1; multiple portals
        """
        # Resolve remote name
        remote = self.resolve_lfc_remote_name(remote)
        # Get current attribute
        portal = self.lfc_portals.get(remote)
        # Exit if already processed
        if portal is not None:
            # Return current portal
            return portal
        # Get remote
        fremote = self.get_lfc_remote_url(remote)
        # Get parts of remote
        host, path = shellutils.identify_host(fremote)
        # No portal if remote is local
        if host is None:
            return
        # Status update
        print(
            "Opening file transfer portal to '%s' (remote '%s')"
            % (host, remote))
        print("  Logging in twice (SSH, then SFTP)")
        # Open portal
        portal = shellutils.SSHPortal(host)
        # Check if remote cache exists
        if not portal.ssh.isdir(path):
            # If not, create it! (using SSH to get correct permissions)
            portal.ssh.mkdir(path)
        # Change directory
        portal.chdir_remote(path)
        # Save it
        self.lfc_portals[remote] = portal
        # Return it
        return portal

    def close_lfc_portal(self, remote=None):
        r"""Close large file transfer portal, if any

        :Call:
            >>> repo.close_lfc_portal(remote=None)
        :Inputs:
            *repo*: :class:`GitRepo`
                Interface to git repository
            *remote*: {``None``} | :class:`str`
                Name of remote, or default
        :Versions:
            * 2022-12-20 ``@ddalle``: v1.0
            * 2023-10-26 ``@ddalle``: v1.1; multiple portals
        """
        # Resolve remote name
        remote = self.resolve_lfc_remote_name(remote)
        # Get current portal
        portal = self.lfc_portals.get(remote)
        # Close it
        if portal is not None:
            portal.close()
        # Reset LFC portal
        self.lfc_portals.pop(remote, None)

   # --- LFC replace-DVC ---
    @run_gitdir
    def lfc_replace_dvc(self):
        r"""Fully subsitute local large file control in place of DVC

        This command will move all ``.dvc`` metadata stub files to the
        same name but with ``.lfc`` as the extension. It will also move
        the ``.dvc/`` folder to ``.lfc/`` and remove the ``.dvc/plots/``
        folder and ``.dvcignore`` file.

        If both ``.dvc/`` and ``.lfc/`` exist, this function will merge
        the caches so that any files in ``.dvc/cache/`` are copied into
        ``.lfc/cache/``.

        It does not recompute any hashes as LFC can work with MD-5
        hashes. It does not compute any new ones, but it can still
        utilize the old ones and have the two intermixed.

        :Call:
            >>> repo.lfc_replace_dvc()
        :Inputs:
            *repo*: :class:`GitRepo`
                Interface to git repository
        :Versions:
            * 2022-12-28 ``@ddalle``: v1.0
            * 2023-03-17 ``@ddalle``: v1.1; delete .dvc/plots first
            * 2023-10-27 ``@ddalle``: v1.2; merge caches
        """
        # Only attempt in working repo
        self.assert_working()
        # Form expected folder names
        flfcdir = os.path.join(self.gitdir, ".lfc")
        fdvcdir = os.path.join(self.gitdir, ".dvc")
        fplotdir = os.path.join(fdvcdir, "plots")
        dvccache = os.path.join(fdvcdir, "cache")
        lfccache = os.path.join(flfcdir, "cache")
        # Check if .dvc/plots folder was there
        if os.path.isdir(fplotdir):
            # Remove it
            self.rm(os.path.join(".dvc", "plots"), r=True)
        # Make sure .dvc exists but not .lfc
        if os.path.isdir(fdvcdir) and not os.path.isdir(flfcdir):
            # Move the folder (using git)
            self.mv(".dvc", ".lfc")
        elif os.path.isdir(dvccache):
            # Combine the caches
            _merge_caches(dvccache, lfccache)
            # Remove anything left in the .dvc/ folder
            shutil.rmtree(fdvcdir)
        # Check for .dvcignore
        if os.path.isfile(".dvcignore"):
            # Remove it
            self.rm(".dvcignore")
        # Find all the "*.dvc" files
        for fdvc in self.find_lfc_files(ext=".dvc"):
            # Form ".lfc" file name
            fbase = fdvc[:-4]
            flfc = fbase + ".lfc"
            # Status update
            print("%s{.dvc -> .lfc}" % fbase)
            # Move the file
            self.mv(fdvc, flfc)

   # --- LFC hooks ---
    def lfc_install_hooks(self, *a, **kw):
        r"""Install full set of git-hooks for this repo

        :Call:
            >>> repo.lfc_install_hooks()
        :Inputs:
            *repo*: :class:`GitRepo`
                Interface to git repository
        """
        self.lfc_install_post_merge(*a, **kw)
        self.lfc_install_pre_push(*a, **kw)

    def lfc_install_post_merge(self, *a, **kw):
        r"""Install ``post-merge`` hook to auto-pull mode=2 files

        :Call:
            >>> repo.lfc_install_post_merge()
        :Inputs:
            *repo*: :class:`GitRepo`
                Interface to git repository
        """
        # This should only be run on working repo
        self.assert_working()
        # Get location of configuration dir
        gitdir = self.get_configdir()
        # Location to hooks dir
        hooksdir = os.path.join(gitdir, "hooks")
        # Location to "post-merge" hook
        fhook = os.path.join(hooksdir, "post-merge")
        # Check for existing file
        if os.path.isfile(fhook):
            print("hooks/post-merge hook already exists; aborting")
            return
        # Write file
        with open(fhook, 'w') as fp:
            fp.write("#!/bin/bash\n\n")
            fp.write("lfc auto-pull\n")
        # Get current file's permissions
        fmod = os.stat(fhook).st_mode
        # Make it executable
        fmod = fmod | 0o100
        # Reset it
        os.chmod(fhook, fmod)

    def lfc_install_pre_push(self, *a, **kw):
        r"""Install ``pre-push`` hook to auto-push some files

        :Call:
            >>> repo.lfc_install_pre_push()
        :Inputs:
            *repo*: :class:`GitRepo`
                Interface to git repository
        """
        # This should only be run on working repo
        self.assert_working()
        # Get location of configuration dir
        gitdir = self.get_configdir()
        # Location to hooks dir
        hooksdir = os.path.join(gitdir, "hooks")
        # Location to "post-merge" hook
        fhook = os.path.join(hooksdir, "pre-push")
        # Check for existing file
        if os.path.isfile(fhook):
            print("hooks/pre-push hook already exists; aborting")
            return
        # Write file
        with open(fhook, 'w') as fp:
            fp.write("#!/bin/bash\n\n")
            fp.write("lfc auto-push\n")
        # Get current file's permissions
        fmod = os.stat(fhook).st_mode
        # Make it executable
        fmod = fmod | 0o100
        # Reset it
        os.chmod(fhook, fmod)

   # --- LFC publish ---
    def lfc_publish(self, *fnames, **kw):
        r"""Add and push one or more large files to remote cache

        :Call:
            >>> repo.lfc_publish(*fnames, **kw)
        :Inputs:
            *repo*: :class:`GitRepo`
                Interface to git repository
            *fnames*: :class:`tuple`\ [:class:`str`]
                Names or wildcard patterns of files
            *mode*: {``None``} | ``1`` | ``2``
                LFC file mode:
        :Versions:
            * 2025-07-22 ``@ddalle``: v1.0
        """
        # Get remote
        remote = kw.get("remote", kw.get("r"))
        # Verbosity setting
        quiet = kw.get("quiet", kw.get("q", False))
        # Get mode
        mode = kw.get("mode", 1)
        # Loop through files
        for fname in fnames:
            # Expand
            fglob = glob.glob(fname)
            # Loop through matches
            for fj in fglob:
                self._lfc_publish(fj, mode, remote, quiet)

    def _lfc_publish(
            self,
            fname: str,
            mode: int = 1,
            remote: bool = None,
            quiet: bool = False):
        # Add file
        self._lfc_add(fname, mode=mode)
        # PUsh it
        self._lfc_push(fname, remote, quiet)

   # --- LFC add ---
    def lfc_add(self, *fnames, **kw):
        r"""Add one or more large files

        :Call:
            >>> repo.lfc_add(*fnames, **kw)
        :Inputs:
            *repo*: :class:`GitRepo`
                Interface to git repository
            *fnames*: :class:`tuple`\ [:class:`str`]
                Names or wildcard patterns of files to add using LFC
        :Versions:
            * 2022-12-28 ``@ddalle``: v1.0
            * 2026-10-16 ``@ddalle``: v1.1; progress indicators only
                shown if STDOUT is a terminal
        """
        # Get mode
        mode = kw.get("mode", 1)
        # Loop through files
        for fname in fnames:
            # Expand
            fglob = glob.glob(fname)
            # Loop through matches
            for fj in fglob:
                self._lfc_add(fj, mode)

    def lfc_set_mode(self, *fnames, **kw):
        r"""Set LFC mode for one or more files

        :Call:
            >>> repo.lfc_set_mode(*fnames, **kw)
        :Inputs:
            *repo*: :class:`GitRepo`
                Interface to git repository
            *fnames*: :class:`tuple`\ [:class:`str`]
                Names or wildcard patterns of files to add using LFC
        """
        # Get mode
        mode = kw.get("mode", 1)
        # Loop through files
        for fname in fnames:
            # Expand
            fglob = glob.glob(fname)
            # Loop through matches
            for fj in fglob:
                self._lfc_set_mode(fj, mode)

    def _lfc_set_mode(self, fname: str, mode=1):
        # Only on working repos
        self.assert_working()
        # Validate mode
        _valid8_mode(mode)
        # Get .lfc file name
        flfc = self.genr8_lfc_filename(fname)
        # Open the file
        lfcinfo = self.read_lfc_file(flfc)
        # Set mode
        lfcinfo["mode"] = mode
        # Get stuff
        fhash = lfcinfo.get("sha256", lfcinfo.get("md5"))
        fsize = lfcinfo.get("size")
        fpath = lfcinfo.get("path")
        # Write LFC metadata stub file
        with open(flfc, "w") as fp:
            fp.write("outs:\n")
            fp.write(f"- sha256: {fhash}\n")
            fp.write(f"  size: {fsize}\n")
            fp.write(f"  path: {fpath}\n")
            fp.write(f"  mode: {mode}\n")

    def _lfc_add(self, fname: str, mode=1):
        # Validate mode
        _valid8_mode(mode)
        # Strip .dvc if necessary
        fname = self.genr8_lfc_ofilename(fname)
        flfc = self.genr8_lfc_filename(fname)
        # Check if it's a folder
        if os.path.isdir(fname):
            # Recurse
            for fj in os.listdir(fname):
                # Add individual files
                self._lfc_add(os.path.join(fname, fj))
            # Don't continue with original dir
            return
        # Make sure main file is ignored
        self._ignore(fname)
        # Current terminal width
        twidth = shutil.get_terminal_size().columns
        # Truncate file name
        fname8 = self._trunc8_fname(fname, 20)
        # Status update
        tty = _stdout_is_tty()
        # Check cache status
        if os.path.isfile(flfc) and self._lfc_status(flfc):
            # Status update
            print(f"File up to date: {fname8}")
            # Stub already added
            return
        # In-terminal status update (cleared after hash completes)
        if tty:
            sys.stdout.write(f"Calculating hash: {fname8}")
            sys.stdout.flush()
        # Generate the hash
        fhash = self.genr8_hash(fname)
        # Clear in-terminal status message
        if tty:
            sys.stdout.write("\r%*s\r" % (twidth, ""))
            sys.stdout.flush()
        # We need the size of the file, too
        finfo = os.stat(fname)
        fsize = finfo.st_size
        # Write LFC metadata stub file
        with open(flfc, "w") as fp:
            fp.write("outs:\n")
            fp.write(f"- sha256: {fhash}\n")
            fp.write(f"  size: {fsize}\n")
            fp.write(f"  path: {os.path.basename(fname)}\n")
            fp.write(f"  mode: {mode}\n")
        # Get cache location
        cachedir = self.get_cachedir()
        # Subdir
        fdir = os.path.join(cachedir, fhash[:2])
        # Cache file
        fcache = os.path.join(fdir, fhash[2:])
        # Create folders
        for _f in (cachedir, fdir):
            if not os.path.isdir(_f):
                os.mkdir(_f)
        # Check for existing cache
        if os.path.isfile(fcache):
            # Status update
            print(f"File in cache: {fname8}")
        elif mode == 3:
            # Move file into cache
            os.rename(fname, fcache)
            # Create a link
            os.symlink(fcache, fname)
            # Make cache file read-only
            set_readonly(fcache)
        else:
            # Copy file into cache
            copyfile(fname, fcache)
        # Add the stub
        self._add(flfc)

    def genr8_hash(self, fname: str):
        r"""Calculate SHA-256 hex digest of a file

        :Call:
            >>> hexhash = repo.genr8_hash(fname)
        :Inputs:
            *repo*: :class:`GitRepo`
                Interface to git repository
            *fname*: :class:`str`
                Name of file to hash
        :Outputs:
            *hexhash*: :class:`str`
                SHA-256 hex digest of file's bytes
        :Versions:
            * 2022-12-28 ``@ddalle``: v1.0
        """
        # Check if file exists
        if not os.path.isfile(fname):
            # Truncate file name
            f1 = self._trunc8_fname(fname, 28)
            raise GitutilsFileNotFoundError(f"Can't hash '{f1}'; no such file")
        # Read the file and calculate SHA-256 hash
        if os.path.getsize(fname) > LARGE_FILE:
            # Separate function
            return genr8_hash_large(fname)
        else:
            # Hash entire file
            h = hashlib.sha256(open(fname, "rb").read())
        # Get the SHA-256 hash out
        return h.hexdigest()

   # --- LFC push ---
    def lfc_push(self, *fnames, **kw):
        r"""Push one or more large files to remote cache

        :Call:
            >>> repo.lfc_push(*fnames, **kw)
        :Inputs:
            *repo*: :class:`GitRepo`
                Interface to git repository
            *fnames*: :class:`tuple`\ [:class:`str`]
                Names or wildcard patterns of files
        :Versions:
            * 2022-12-28 ``@ddalle``: v1.0
            * 2026-10-16 ``@ddalle``: v1.1; progress indicators only
                shown if STDOUT is a terminal
        """
        # Get remote
        remote = kw.get("remote", kw.get("r"))
        # Select mode to use
        mode = kw.get("mode")
        _valid8n_mode(mode)
        # Verbosity setting
        quiet = kw.get("quiet", kw.get("q", False))
        # Expand file list
        lfcfiles = self.genr8_lfc_glob(*fnames, mode=mode)
        # Loop through files
        for flfc in lfcfiles:
            # Push
            self._lfc_push(flfc, remote, quiet)

    def _lfc_push(self, fname: str, remote=None, quiet=False):
        # Resolve remote name
        remote = self.resolve_lfc_remote_name(remote)
        # Get info
        lfcinfo = self.read_lfc_file(fname)
        # Get name of original file name (for progress indicator)
        flarge = self.genr8_lfc_ofilename(fname)
        # Check if file is in the cache
        if not self._check_cache(lfcinfo):
            # Truncate long file names
            f1 = self._trunc8_fname(flarge, 31)
            # Status
            print("File '%s' is not in local cache" % f1)
            return
        # Unpack MD5 hash
        fhash = lfcinfo.get("sha256", lfcinfo.get("md5"))
        # Get remote location
        fremote = self.get_lfc_remote_url(remote)
        # Split host
        host, _ = shellutils.identify_host(fremote)
        # Check remote/local
        if host is None:
            self._lfc_push_local(fhash, remote, flarge, quiet)
        else:
            self._lfc_push_ssh(fhash, remote, flarge, quiet)

    def _lfc_push_ssh(self, fhash, remote, fname, quiet=False):
        # Get source file
        fsrc = os.path.join(self.get_cachedir(), fhash[:2], fhash[2:])
        # Expand remote
        remote = self.resolve_lfc_remote_name(remote)
        # Get remote location
        fremote = self.get_lfc_remote_url(remote)
        # Get parts of remote
        _, path = shellutils.identify_host(fremote)
        # Get portal
        portal = self.make_lfc_portal(remote)
        # Ensure correct folder
        portal.chdir_remote(path)
        # Get target file
        ftargdir = fhash[:2]
        ftarg = posixpath.join(ftargdir, fhash[2:])
        # Create target folder if needed
        if not portal.ssh.isdir(ftargdir):
            portal.ssh.mkdir(ftargdir)
        # Test if file exists
        if portal.ssh.isfile(ftarg):
            # Up-to-date
            if not quiet:
                # Truncate long file name
                f1 = self._trunc8_fname(fname, 6 + len(remote))
                # Status update
                print(f"{f1} [{remote}]")
        else:
            # One-line status update if STDOUT is not a terminal
            if not _stdout_is_tty():
                # Get size in MB
                mb = os.path.getsize(fsrc) // MB
                # Truncate long file name
                f1 = self._trunc8_fname(fname, 26 + len(remote))
                # Status update
                print(f"Uploading '{f1}' ({mb} MB) [{remote}]")
            # Upload it
            try:
                portal.put(fsrc, ftarg, fprog=fname)
            except shellutils.ShellutilsTransferError as err:
                # Report failure but continue w/ other files
                print(f"Failed to upload '{fname}' [{remote}]\n  {err}")

    def _lfc_push_local(self, fhash, remote, fname, quiet=False):
        # Get remote location
        fremote = self.get_lfc_remote_url(remote)
        # Get source file
        fsrc = os.path.join(self.get_cachedir(), fhash[:2], fhash[2:])
        # Get target file
        ftargdir = os.path.join(fremote, fhash[:2])
        ftarg = os.path.join(ftargdir, fhash[2:])
        # Test if target remote exists
        if not os.path.isdir(fremote):
            os.mkdir(fremote)
        # Test if target folder exists
        if not os.path.isdir(ftargdir):
            os.mkdir(ftargdir)
        # Test if file exists
        if os.path.isfile(ftarg):
            # Up-to-date
            if not quiet:
                # Truncate long file name
                f1 = self._trunc8_fname(fname, 6 + len(remote))
                # Status update
                print(f"{f1} [{remote}]")
        else:
            # Truncate long file name
            f1 = self._trunc8_fname(fname, len(remote) + 14)
            # Status update
            print(f"{f1} [local -> {remote}]")
            # Copy it; create file handle in order to respect ACLs
            copyfile(fsrc, ftarg)

   # --- LFC pull ---
    def lfc_pull(self, *fnames, **kw):
        r"""Pull one or more large files from remote cache

        :Call:
            >>> repo.lfc_pull(*fnames, **kw)
        :Inputs:
            *repo*: :class:`GitRepo`
                Interface to git repository
            *fnames*: :class:`tuple`\ [:class:`str`]
                Names or wildcard patterns of files
            *mode*: {``None``} | ``1`` | ``2``
                LFC file mode:
            *f*, *force*: ``True`` | {``False``}
                Delete uncached working file if present
        :Versions:
            * 2022-12-28 ``@ddalle``: v1.0
            * 2023-11-08 ``@ddalle``: v1.1; add *mode*
            * 2026-10-16 ``@ddalle``: v1.2; progress indicators only
                shown if STDOUT is a terminal
        """
        # Get remote
        remote = kw.get("remote", kw.get("r"))
        # Get mode
        mode = kw.get("mode")
        # Verbosity setting
        quiet = kw.get("quiet", kw.get("q", False))
        # Overwrite setting
        force = kw.get("force", kw.get("f", False))
        # Expand list of files
        lfcfiles = self.genr8_lfc_glob(*fnames, mode=mode)
        # Loop through matches
        for flfc in lfcfiles:
            # Pull
            self._lfc_pull(flfc, remote, quiet, force)

    def _lfc_pull(self, fname: str, remote=None, quiet=False, force=False):
        # Fetch (download/copy) file to local cache
        ierr = self._lfc_fetch(fname, remote, quiet)
        # Check it out
        if ierr == IERR_OK:
            self._lfc_checkout(fname, force=force)

    def _lfc_fetch(self, fname: str, remote=None, quiet=False):
        # Resolve remote name
        remote = self.resolve_lfc_remote_name(remote)
        # Get info
        lfcinfo = self.read_lfc_file(fname)
        # Get original file name
        flarge = self.genr8_lfc_ofilename(fname)
        # Unpack MD5 hash
        fhash = lfcinfo.get("sha256", lfcinfo.get("md5"))
        # Get cache file name
        fcache = os.path.join(self.get_cachedir(), fhash[:2], fhash[2:])
        # Check if file is present in the cache
        if os.path.isfile(fcache):
            # Status update
            f1 = self._trunc8_fname(flarge, 17)
            # Status update
            if not quiet:
                print(f"{f1} [local]")
            # Done
            return IERR_OK
        # Get remote location
        fremote = self.get_lfc_remote_url(remote)
        # Split host name and path
        host, _ = shellutils.identify_host(fremote)
        # Check remote/local
        if host is None:
            return self._lfc_fetch_local(fhash, remote, flarge)
        else:
            return self._lfc_fetch_ssh(fhash, remote, flarge)

    def _lfc_fetch_ssh(self, fhash, remote, fname: str):
        # Get remote location
        fremote = self.get_lfc_remote_url(remote)
        # Get parts of remote
        _, path = shellutils.identify_host(fremote)
        # Get portal
        portal = self.make_lfc_portal(remote)
        # Ensure correct folder
        portal.chdir_remote(path)
        # Get source file
        fsrc = posixpath.join(fhash[:2], fhash[2:])
        # Cache folder
        fcache = self.get_cachedir()
        # Get target file
        ftargdir = os.path.join(fcache, fhash[:2])
        ftarg = os.path.join(ftargdir, fhash[2:])
        # Make sure cache folder exists
        self.make_cachedir()
        # Create target folder if needed
        if not os.path.isdir(ftargdir):
            os.mkdir(ftargdir)
        # Check if remote cache contains file
        if not portal.ssh.isfile(fsrc):
            # Truncate long file name
            f1 = self._trunc8_fname(fname, 30)
            # Status update and exit
            print("Remote cache missing file '%s'" % f1)
            return IERR_FILE_NOT_FOUND
        # One-line status update if STDOUT is not a terminal
        if not _stdout_is_tty():
            # Get size in MB
            mb = portal.getsize_remote(fsrc) // MB
            # Truncate long file name
            f1 = self._trunc8_fname(fname, 28 + len(remote))
            # Status update
            print(f"Downloading '{f1}' ({mb} MB) [{remote}]")
        # Copy file
        try:
            portal.get(fsrc, ftarg, fprog=fname)
        except shellutils.ShellutilsTransferError as err:
            # Report failure but continue w/ other files
            print(f"Failed to download '{fname}' [{remote}]\n  {err}")
            return IERR_TRANSFER
        return IERR_OK

    def _lfc_fetch_local(self, fhash, remote, fname: str):
        # Get remote location
        fremote = self.get_lfc_remote_url(remote)
        # Get source file
        fsrc = os.path.join(fremote, fhash[:2], fhash[2:])
        # Get target file
        ftargdir = os.path.join(self.get_cachedir(), fhash[:2])
        ftarg = os.path.join(ftargdir, fhash[2:])
        # Make sure cache folder exists
        self.make_cachedir()
        # Create target folder if needed
        if not os.path.isdir(ftargdir):
            os.mkdir(ftargdir)
        # Check if remote cache contains file
        if not os.path.isfile(fsrc):
            # Truncate long file name
            f1 = self._trunc8_fname(fname, 30)
            # Status update and exit
            print("Remote cache missing file '%s'" % f1)
            return IERR_FILE_NOT_FOUND
        # Truncate long file name
        f1 = self._trunc8_fname(fname, len(remote) + 14)
        # Status update
        print(f"{f1} [{remote} -> local]")
        # Copy file
        copyfile(fsrc, ftarg)
        return IERR_OK

   # --- LFC checkout --
    def lfc_checkout(self, *fnames, **kw):
        r"""Checkout one or more large files from current ``.lfc`` stub

        :Call:
            >>> repo.lfc_checkout(*fnames, **kw)
        :Inputs:
            *repo*: :class:`GitRepo`
                Interface to git repository
            *fnames*: :class:`tuple`\ [:class:`str`]
                Names or wildcard patterns of files
            *f*, *force*: ``True`` | {``False``}
                Delete uncached working file if present
        :Versions:
            * 2023-10-24 ``@ddalle``: v1.0
            * 2025-06-12 ``@ddalle``: v1.1; remove req for 1+ fname
        """
        # Expand list of files
        lfcfiles = self.genr8_lfc_glob(*fnames)
        # Overwrite option
        force = kw.get("f", kw.get("force", False))
        # Loop through files
        for flfc in lfcfiles:
            # Checkout single file
            self._lfc_checkout(flfc, force=force)

    def _lfc_checkout(self, fname: str, force: bool = False):
        # Only appropriate in working repos
        self.assert_working()
        # Strip .lfc if necessary
        fwork = self.genr8_lfc_ofilename(fname)
        flfc = self.genr8_lfc_filename(fname)
        # Get info
        lfcinfo = self.read_lfc_file(flfc)
        # Get file mode
        mode = self.read_lfc_mode(fname)
        # Unpack hash from .lfc hook
        fhash_sha256 = lfcinfo.get("sha256")
        fhash = lfcinfo.get("sha256", lfcinfo.get("md5"))
        # Get path to cache
        cachedir = self.get_cachedir()
        # Get cache file name
        fcache = self._cachefile(fwork)
        # Check if file is present in the cache
        if not os.path.isfile(fcache):
            # Truncate long file name
            f1 = self._trunc8_fname(fwork, 32)
            # Raise exception
            print(f"Can't checkout '{f1}'; not in cache")
            return
        # Check status
        up_to_date = self._lfc_status(fwork)
        # Exit if file is up-to-date
        if up_to_date:
            return
        # Check for existing file that's not up-to-date
        if os.path.isfile(fwork) or os.path.islink(fwork):
            # Calculate hash of existing file
            try:
                hash1 = self.genr8_hash(fwork)
            except MemoryError:  # pragma no cover
                # Too big to read;- assume up-to-date for simplicity
                return
            # Check if it's the same hash
            # Don't bother if hash is not SHA-256
            up_to_date = (fhash_sha256 is None) or (hash1 == fhash)
            # Exit if up-to-date
            if up_to_date:
                return  # pragma: no cover
            # Get path to cached version of existing file
            fhash1 = os.path.join(cachedir, hash1[:2], hash1[2:])
            # Check if file is present
            if not os.path.isfile(fhash1) and not force:
                # Truncate file name
                f1 = self._trunc8_fname(fwork, 42)
                # Raise exceptoin
                raise LFCCheckoutError(
                    f"Can't checkout '{f1}'; existing uncached file")
            # Remove the file
            os.remove(fwork)
        # Create workiing file
        if mode == 3:
            # Create link
            os.symlink(fcache, fwork)
        else:
            # Copy file
            copyfile(fcache, fwork)
        # Make sure working file is older than stub
        set_older(fwork, flfc)

    def _cachefile(self, fname: str) -> str:
        # Strip .lfc if necessary
        fname = self.genr8_lfc_ofilename(fname)
        # Get info
        lfcinfo = self.read_lfc_file(fname)
        # Unpack hash from .lfc hook
        fhash = lfcinfo.get("sha256", lfcinfo.get("md5"))
        # Get path to cache
        cachedir = self.get_cachedir()
        # Get cache file name
        return os.path.join(cachedir, fhash[:2], fhash[2:])

   # --- LFC purge ---
    def lfc_purge(self, *fnames, **kw):
        r"""Purge one or more large files from working copy and cache

        :Call:
            >>> repo.lfc_purge(*fnames, **kw)
        :Inputs:
            *repo*: :class:`GitRepo`
                Interface to git repository
            *fnames*: :class:`tuple`\ [:class:`str`]
                Names or wildcard patterns of files
            *remote*: {``None``} | :class:`str`
                Name of remote to check
            *force*: ``True`` | {``False``}
                Option to purge w/o checking *remote*
            *quiet*: ``True`` | {``False``}
                Option to suppress STDOUT status messages
        :Versions:
            * 2024-10-12 ``@ddalle``: v1.0
        """
        # Select mode to use
        mode = kw.get("mode")
        _valid8n_mode(mode)
        # Get remote
        remote = kw.get("remote")
        # Expand file list
        lfcfiles = self.genr8_lfc_glob(*fnames, mode=mode)
        # Loop through files
        for flfc in lfcfiles:
            # Push
            self._lfc_purge(flfc, remote)

    def _lfc_purge(
            self,
            fname: str,
            remote: Optional[str] = None,
            quiet: bool = False,
            force: bool = False):
        # Strip .lfc if necessary
        flfc = self.genr8_lfc_filename(fname)
        fwork = self.genr8_lfc_ofilename(fname)
        # Resolve remote
        remote = self.resolve_lfc_remote_name(remote)
        # Get cache file name
        fcache = self._cachefile(flfc)
        # Truncate working file if long
        f1 = self._trunc8_fname(fwork, 20 + len(remote))
        # Check if we should do checks before deleting
        if not force:
            # Check if file is present on remote
            if not self.check_remote_cache(flfc, remote):
                # Status update
                if not quiet:
                    # Print status
                    print(f"'{f1}' not in remote '{remote}'")
                return
        # Test if working file exists
        if os.path.isfile(fwork) and self._lfc_status(fwork, cache=False):
            # Status update
            if not quiet:
                print(f"rm '{f1}'")
            # Remove the working file
            os.remove(fwork)
        # Test if file exists in cache
        if os.path.isfile(fcache):
            # Get path to cache
            cachedir = self.get_cachedir()
            frel = os.path.relpath(fcache, cachedir)
            # Status update
            if not quiet:
                f2 = f"{frel[:9]}..."
                print(f"rm '{f2}' ({f1})")
            # Remove the file
            os.remove(fcache)

    def check_remote_cache(
            self,
            fname: str,
            remote: Optional[str] = None) -> bool:
        r"""Check if a file is in a remote's cache

        :Call:
            >>> is_cached = repo.check_remote_cache(fname, remote)
        :Inputs:
            *repo*: :class:`GitRepo`
                Interface to git repository
            *fname*: :class:`str`
                Name of file to check
            *remote*: {``None``} | :class:`str`
                Name of large file remote
        :Outputs:
            *is_cached*: :class:`bool`
                Whether *fname* is represented in cache of *remote*
        """
        # Add .lfc if necessary
        flfc = self.genr8_lfc_filename(fname)
        # Get info
        lfcinfo = self.read_lfc_file(flfc)
        # Get hash
        fhash = lfcinfo.get("sha256", lfcinfo.get("md5", ""))
        # Check if present
        return self._check_remote_cache(fhash, remote)

    def _check_remote_cache(
            self,
            fhash: str,
            remote: Optional[str] = None) -> bool:
        # Resolve remote name
        remote = self.resolve_lfc_remote_name(remote)
        # Get remote location
        fremote = self.get_lfc_remote_url(remote)
        # Split host name and path
        host, _ = shellutils.identify_host(fremote)
        # Check remote/local
        if host is None:
            return self._check_remote_cache_local(fhash, remote)
        else:
            return self._check_remote_cache_ssh(fhash, remote)

    def _check_remote_cache_local(self, fhash: str, remote: str) -> bool:
        # Get remote location
        fremote = self.get_lfc_remote_url(remote)
        # Get path to file
        fabs = os.path.join(fremote, fhash[:2], fhash[2:])
        # Check if the file exists
        return os.path.isfile(fabs)

    def _check_remote_cache_ssh(self, fhash: str, remote: str) -> bool:
        # Get remote location
        fremote = self.get_lfc_remote_url(remote)
        # Get parts of remote
        _, path = shellutils.identify_host(fremote)
        # Get portal
        portal = self.make_lfc_portal(remote)
        # Ensure correct folder
        portal.chdir_remote(path)
        # Get path to cache file relative to base of cache
        frel = posixpath.join(fhash[:2], fhash[2:])
        # Check if remote cache contains file
        return portal.ssh.isfile(frel)

   # --- LFC uncache ---
    def lfc_uncache(self, *fnames, **kw):
        r"""Delete file from cache if working file present

        :Call:
            >>> repo.lfc_purge(*fnames, **kw)
        :Inputs:
            *repo*: :class:`GitRepo`
                Interface to git repository
            *fnames*: :class:`tuple`\ [:class:`str`]
                Names or wildcard patterns of files
            *quiet*: ``True`` | {``False``}
                Option to suppress STDOUT status messages
        :Versions:
            * 2025-07-22 ``@ddalle``: v1.0
        """
        # Get verbosity
        quiet = kw.get("quiet", False)
        # Expand file list
        lfcfiles = self.genr8_lfc_glob(*fnames)
        # Loop through files
        for flfc in lfcfiles:
            # Push
            self._lfc_uncache(flfc, quiet)

    def _lfc_uncache(self, fname: str, quiet: bool = False):
        # Strip .lfc if necessary
        flfc = self.genr8_lfc_filename(fname)
        fwork = self.genr8_lfc_ofilename(fname)
        # Get cache file name
        fcache = self._cachefile(flfc)
        # Truncate working file if long
        f1 = self._trunc8_fname(fwork, 22)
        # Test if file exists in cache
        if os.path.isfile(fcache):
            # Get path to cache
            cachedir = self.get_cachedir()
            frel = os.path.relpath(fcache, cachedir)
            # Status update
            if not quiet:
                f2 = f"{frel[:9]}..."
                print(f"rm '{f2}' ({f1})")
            # Remove the file
            os.remove(fcache)

   # --- LFC clean ---
    def lfc_clean(
            self,
            remote: Optional[str] = None,
            quiet: bool = False,
            **kw):
        r"""Delete orphan files from local cache if present on remote

        A file in the local cache is deleted only if (a) no current
        ``.lfc`` file (see ``lfc ls-files``) points to it and (b) it is
        present on the selected remote, since anything deleted from the
        local cache can be recovered from the remote.

        :Call:
            >>> repo.lfc_clean(remote=None, quiet=False)
        :Inputs:
            *repo*: :class:`GitRepo`
                Interface to git repository
            *remote*: {``None``} | :class:`str`
                Name of remote to check (else use default remote)
            *quiet*: ``True`` | {``False``}
                Option to suppress STDOUT status messages
        :Versions:
            * 2026-10-16 ``@ddalle``: v1.0
        """
        # Resolve remote
        remote = self.resolve_lfc_remote_name(remote)
        # Make sure there is a remote to check against
        if remote is None:
            raise GitutilsValueError(
                "No remote specified and no default remote set")
        # Get hash of each file referenced by a current .lfc file
        hashes = set()
        # Loop through current .lfc files
        for flfc in self.find_lfc_files():
            # Get hash of large file pointed to by *flfc*
            fhash = self.get_lfc_hash(flfc)
            # Add it if read successfully
            if fhash:
                hashes.add(fhash)
        # Path to local cache
        cachedir = self.get_cachedir()
        # Check for empty cache
        if not os.path.isdir(cachedir):
            return
        # Loop through hash-prefix folders in local cache
        for fpart1 in os.listdir(cachedir):
            # Path to candidate hash-prefix folder
            fdir = os.path.join(cachedir, fpart1)
            # Cache files live in two-character folders only
            if (len(fpart1) != 2) or not os.path.isdir(fdir):
                continue
            # Loop through entries in hash-prefix folder
            for fpart2 in os.listdir(fdir):
                # Path to cache file
                fcache = os.path.join(fdir, fpart2)
                # Skip sub-folders
                if not os.path.isfile(fcache):
                    continue
                # Reconstruct hash from folder and file names
                fhash = fpart1 + fpart2
                # Skip files pointed to by current .lfc files
                if fhash in hashes:
                    continue
                # Truncated name for status messages
                frel = os.path.relpath(fcache, cachedir)
                f2 = f"{frel[:9]}..."
                # Skip files that are not backed up on the remote
                if not self._check_remote_cache(fhash, remote):
                    # Status update
                    if not quiet:
                        print(f"'{f2}' not in remote '{remote}'")
                    continue
                # Status update
                if not quiet:
                    print(f"rm '{f2}'")
                # Remove the file
                os.remove(fcache)

   # --- LFC show ---
    def lfc_show(self, fname: str, ref=None, **kw):
        r"""Show the contents of an LFC file from a local cache

        :Call:
            >>> contents = repo.lfc_show(fname)
        :Inputs:
            *repo*: :class:`GitRepo`
                Interface to git repository
            *fname*: :class:`str`
                Name of original file or large file stub
            *ref*: {``None``} | :class:`str`
                Optional git reference (default ``HEAD`` on bare repo)
        :Outputs:
            *contents*: :class:`bytes`
                Contents of large file read from LFC cache
        :Versions:
            * 2011-12-22 ``@ddalle``: v1.0
        """
        # Get name of LFC metadata file
        flfc = self.genr8_lfc_filename(fname)
        forig = self.genr8_lfc_ofilename(fname)
        # Check if LFC file
        if len(self.ls_tree(flfc, ref=ref)) == 0:
            # Just try to show it
            if len(self.ls_tree(forig, ref=ref)) == 0:
                # Truncate long file name
                f1 = self._trunc8_fname(forig, 20)
                print(f"No git/lfc file '{f1}'")
                return
            # Read file if passing above test
            return self.show(forig, ref=ref)
        # Get hash
        fhash = self.get_lfc_hash(flfc, ref=ref)
        # Get path to large file relative to cache dir
        fcached = os.path.join(fhash[:2], fhash[2:])
        # List of possible caches to search
        cachedirs = [self.get_cachedir()]
        # Loop through remotes
        for remote in self.list_lfc_remotes():
            # Get url
            url = self.get_lfc_remote_url(remote)
            # Split parts
            host, path = shellutils.identify_host(url)
            # Check if non-SSH path available
            if host is None:
                cachedirs.append(path)
        # Loop through candidates
        for cachedir in cachedirs:
            # Absolute file name
            fabs = os.path.join(cachedir, fcached)
            # Check if file exists
            if os.path.isfile(fabs):
                break
        else:
            # File not found
            return
        # Read the file
        return open(fabs, 'rb').read()

   # --- LFC info ---
    def get_lfc_hash(self, fname: str, ref=None):
        r"""Get hash code used by LFC for a large file

        :Call:
            >>> hashcode = repo.read_lfc_file(fname, ref=None)
        :Inputs:
            *repo*: :class:`GitRepo`
                Interface to git repository
            *fname*: :class:`str`
                Name of original file or large file stub
            *ref*: {``None``} | :class:`str`
                Optional git reference (default ``HEAD`` on bare repo)
        :Outputs:
            *hashcode*: :class:`str`
                SHA-256 hash code from LFC file (MD-5 if added by DVC)
        :Versions:
            * 2011-12-22 ``@ddalle``: v1.0
        """
        # Read into of file
        info = self.read_lfc_file(fname, ref=ref)
        # Get hash
        return info.get("sha256", info.get("md5"))

    def read_lfc_file(self, fname: str, ref=None, ext=None):
        r"""Read status information from large file stub

        :Call:
            >>> info = repo.read_lfc_file(fname, ref=None, ext=None)
        :Inputs:
            *repo*: :class:`GitRepo`
                Interface to git repository
            *fname*: :class:`str`
                Name of original file or large file stub
            *ref*: {``None``} | :class:`str`
                Optional git reference (default ``HEAD`` on bare repo)
            *ext*: {``None``} | ``".dvc"`` | ``".lfc"``
                Large file metadata stub file extension
        :Outputs:
            *info*: :class:`dict`
                Dictionary of information about large file
            *info["sha256"]*: :class:`str`
                Hex string of SHA-256 hash of file
            *info["md5"]*: :class:`str`
                Hex string of MD-5 hash of file added by ``dvc``
            *info["size"]*: :class:`str`
                String of integer of number of bytes in large file
            *info["path"]*: :class:`str`
                Name of original file
        :Versions:
            * 2011-12-20 ``@ddalle``: v1.0
        """
        # Get name of LFC metadata file
        fname = self.genr8_lfc_filename(fname, ext=ext)
        # Check if bare repo
        if self.bare or ref is not None:
            # Make sure the file exists
            if len(self.ls_tree(fname, ref=ref)) == 0:
                f1 = self._trunc8_fname(fname, 20)
                raise GitutilsFileNotFoundError(f"No file '{f1}' in repo")
            # Read the file, assume UTF-8 encoding
            txt = self.show(fname, ref=ref).decode("utf-8")
            # Parse as YAML
            info = yaml.safe_load(txt)
        else:
            # Make sure file exists
            assert_isfile(fname)
            # Read it
            with open(fname, "r") as fp:
                info = yaml.safe_load(fp)
        # Get the outputs
        return info["outs"][0]

    def read_lfc_mode(self, fname: str, ref=None, ext=None) -> int:
        r"""Read LFC file mode for a tracked file

        :Call:
            >>> mode = repo.read_lfc_mode(fname, ref=None)
        :Inputs:
            *repo*: :class:`GitRepo`
                Interface to git repository
            *fname*: :class:`str`
                Name of original file or large file stub
            *ref*: {``None``} | :class:`str`
                Optional git reference (default ``HEAD`` on bare repo)
        :Outputs:
            *mode*: ``1`` | ``2``
                LFC file mode:

                * ``1``: Only push/pull file on-demand
                * ``2``: Automatically push/pull most recent version
        :Versions:
            * 2023-11-08 ``@ddalle``: v1.0
        """
        # Read the file
        lfcinfo = self.read_lfc_file(fname, ref=ref, ext=ext)
        # Get mode
        return int(lfcinfo.get("mode", 1))

   # --- LFC search ---
    def find_lfc_files(self, pattern=None, ext=None, mode=None, **kw) -> list:
        r"""Find all large file stubs

        :Call:
            >>> lfcfiles = repo.find_lfc_files(pattern=None, ext=None)
        :Inputs:
            *repo*: :class:`GitRepo`
                Interface to git repository
            *pattern*: {``None``} | :class:`str`
                Pattern to restrict search of large file stubs
            *ext*: {``None``} | ``".lfc"`` | ``".dvc"``
                Optional manual working stub extension to use
        :Outputs:
            *lfcfiles*: :class:`list`\ [:class:`str`]
                List of large file stubs, each ending with *ext*
        :Versions:
            * 2022-12-20 ``@ddalle``: v1.0
            * 2022-12-28 ``@ddalle``: v1.1; bug fix for empty result
            * 2023-10-26 ``@ddalle``: v2.0
                - use ``ls_tree()`` instead of calling ``git ls-files``
                - works with ``lfc add data/`` or similar

            * 2023-11-08 ``@ddalle``: v2.1; add *mode*
        """
        # Get extension
        if ext is None:
            ext = self.get_lfc_ext()
        # Default: all .lfc files
        default_pattern = f"*{ext}"
        # Apply default pattern
        pat = default_pattern if pattern is None else pattern
        # If pattern does not end with extension, add it
        if not pat.endswith(ext[1:]):
            pat = pat.rstrip(".*") + default_pattern
        # Get all tracked files (relative to CWD if working repo)
        all_files = self.ls_tree(r=True)
        # Include files added but not committed
        if not self.bare:
            # Get status files
            statusdict = self.status()
            # Loop through files; potentially including each one
            for frel in statusdict:
                # Check if file is (a) in PWD and (b) not already found
                if not frel.startswith("..") and (frel not in all_files):
                    all_files.append(frel)
        # Filter against the pattern
        lfcmatches = fnmatch.filter(all_files, pat)
        lfcfiles = []
        # Loop through matches
        for flfc in lfcmatches:
            # Check file mode
            modej = self.read_lfc_mode(flfc, ext=ext)
            # Check if it matches target
            if (mode is None) or (mode == modej):
                lfcfiles.append(flfc)
        # Output
        return lfcfiles

    def genr8_lfc_glob(self, *fnames, mode=None):
        r"""Generate list of ``.lfc`` files matchin one or more pattern

        :Call:
            >>> lfcfiles = repo.genr8_lfc_glob(*fnames, mode=None)
        :Inputs:
            *repo*: :class:`GitRepo`
                Interface to git repository
            *fnames*: :class:`tuple`\ [:class:`str`]
                List of file name patterns to search for
            *mode*: {``None``} | ``1`` | ``2``
                LFC file mode to search for
        :Outputs:
            *lfcfiles*: :class:`list`\ [:class:`str`]
                List of matching ``.lfc`` files
        """
        # Default to (None,) if no inputs
        patterns = (None,) if len(fnames) == 0 else fnames
        # Initialize glob
        fglob = []
        # Loop through patterns
        for pat in patterns:
            # Find matches
            fglobj = self.find_lfc_files(pat, mode=mode)
            # Append to overall list
            for fj in fglobj:
                # Check for duplicates from previous *pat*
                if fj not in fglob:
                    fglob.append(fj)
        # Output
        return fglob

   # --- LFC status ---
    def _lfc_status(self, flfc: str, cache: bool = True) -> bool:
        r"""Check if the LFC status of a large file is up-to-odate

        :Call:
            >>> status = repo._lfc_status(flfc, cache=True)
        :Inputs:
            *repo*: :class:`GitRepo`
                Interface to git repository
            *flfc*: :class:`str`
                Name of file
            *cache*: {``True``} | ``False``
                Include local cache check in status
        :Outputs:
            *status*: ``True`` | ``False``
                Whether file is up-to-date
        :Versions:
            * 2022-12-28 ``@ddalle``: v1.0
            * 2023-10-30 ``@ddalle``: v2.0
                - recompute hash instead of comparing mod times
                - allow input to be original file name (not .lfc)
                - more generic

            * 2024-10-14 ``@ddalle``: v2.1
                - add back in mtime check after change to checkout()

            * 2024-10-21 ``@ddalle``: v2.2
                - add *cache* kwarg
        """
        # Get metadata file name
        flfc = self.genr8_lfc_filename(flfc)
        # Check if there's no .lfc file
        if not os.path.isfile(flfc):
            return False
        # Get info
        lfcinfo = self.read_lfc_file(flfc)
        # Get base file name (no folder) of original file
        fbase = lfcinfo.get("path")
        # Use same root as *flfc*
        fname = os.path.join(os.path.dirname(flfc), fbase)
        # Check if file present
        if not os.path.isfile(fname):
            return False
        # Get anticipated file size
        lfcsize = lfcinfo.get("size", 0)
        # Get file infos
        finfo = os.stat(fname)
        # Check for matching size
        if finfo.st_size != lfcsize:
            return False
        # Check if file is in cache
        if cache and not self._check_cache(lfcinfo):
            return False
        # Check dates
        if os.path.getmtime(flfc) > os.path.getmtime(fname):
            return True
        # Gemerate hash
        hash1 = self.genr8_hash(fname)
        # Hahs from info file
        hashinfo = lfcinfo.get("sha256", lfcinfo.get("md5"))
        # Check if file is the same
        return hash1 == hashinfo

    def lfc_status(self, *fnames, mode=None, **kw):
        r"""Print status of large files and stray ignored files

        This first lists any large files whose working copy differs from
        the version recorded in the corresponding ``.lfc`` file. Then it
        lists any files that are ignored by git but not within an
        ignored folder and not tracked by LFC.

        :Call:
            >>> repo.lfc_status(*fnames, mode=None, short=False)
        :Inputs:
            *repo*: :class:`GitRepo`
                Interface to git repository
            *fnames*: :class:`tuple`\ [:class:`str`]
                Names or wildcard patterns of large files to check
            *mode*: {``None``} | ``1`` | ``2`` | ``3``
                Only check large files with this LFC mode
            *short*: ``True`` | {``False``}
                Print one line per file with ``M`` or ``U`` status code
        """
        # Only in working repos
        self.assert_working()
        # Find modified large files
        modified = self.find_lfc_modified(*fnames, mode=mode)
        # Find ignored files that LFC doesn't know about
        ignored = self.find_ignored_files()
        # Check for short format
        if kw.get("short", False):
            for fname in modified:
                print(f"M {fname}")
            for fname in ignored:
                print(f"U {fname}")
            return
        # Check for clean status
        if len(modified) == 0 and len(ignored) == 0:
            print("Large files up to date; no stray ignored files")
            return
        # Report modified large files
        if len(modified):
            print("Large files with changes not added:")
            print('  (use "lfc add <file>..." to update)')
            for fname in modified:
                print(f"\tmodified: {fname}")
            print("")
        # Report ignored files
        if len(ignored):
            print("Ignored files outside of ignored folders:")
            print('  (use "lfc add <file>..." to track with LFC)')
            for fname in ignored:
                print(f"\t{fname}")
            print("")

    def find_lfc_modified(self, *fnames, mode=None) -> list:
        r"""Find large files whose working copy has been updated

        Large files that are not checked out are not reported.

        :Call:
            >>> filelist = repo.find_lfc_modified(*fnames, mode=None)
        :Inputs:
            *repo*: :class:`GitRepo`
                Interface to git repository
            *fnames*: :class:`tuple`\ [:class:`str`]
                Names or wildcard patterns of large files to check
            *mode*: {``None``} | ``1`` | ``2`` | ``3``
                Only check large files with this LFC mode
        :Outputs:
            *filelist*: :class:`list`\ [:class:`str`]
                Names of modified large files (without ``.lfc``)
        """
        # Only in working repos
        self.assert_working()
        # Current terminal width
        twidth = shutil.get_terminal_size().columns
        # Initialize output
        filelist = []
        # Loop through matching .lfc files
        for flfc in self.genr8_lfc_glob(*fnames, mode=mode):
            # Get name of working file
            fname = self.genr8_lfc_ofilename(flfc)
            # Skip files that are not checked out
            if not os.path.isfile(fname):
                continue
            # Check status (may calculate hash)
            if not self._lfc_status(flfc, cache=False):
                filelist.append(fname)
        # Clear any hash progress indicator
        if sys.stdout.isatty():
            sys.stdout.write("\r%*s\r" % (twidth, ""))
            sys.stdout.flush()
        # Output
        return filelist

    def find_ignored_files(self) -> list:
        r"""Find ignored files that aren't in ignored folders or LFC

        Only files in the current folder or a subfolder thereof are
        considered. Files that are themselves ignored are reported, but
        files within an ignored folder are not. Working copies of large
        files tracked by LFC and files in ``.lfc/`` are skipped.

        :Call:
            >>> filelist = repo.find_ignored_files()
        :Inputs:
            *repo*: :class:`GitRepo`
                Interface to git repository
        :Outputs:
            *filelist*: :class:`list`\ [:class:`str`]
                Names of ignored files relative to current folder
        """
        # Only in working repos
        self.assert_working()
        # Get extension
        ext = self.get_lfc_ext()
        # Absolute path to LFC folder
        lfcdir = os.path.join(self.gitdir, ".lfc") + os.sep
        # List ignored files, but not contents of ignored folders
        cmd = [
            "git", "status", "-s", "--ignored=matching", "-uall", "--", "."]
        stdout = self.check_o(cmd)
        # Initialize output
        filelist = []
        # Loop through lines
        for line in stdout.split("\n"):
            # Only process ignored files
            if not line.startswith("!! "):
                continue
            # Get file name, removing quotes if needed
            fname = line[3:].rstrip()
            if fname.startswith('"') and fname.endswith('"'):
                fname = fname[1:-1]
            # Skip ignored folders
            if fname.endswith("/"):
                continue
            # Skip working copies of LFC-tracked files
            if os.path.isfile(fname + ext):
                continue
            # Skip LFC's own files
            if os.path.abspath(fname).startswith(lfcdir):
                continue
            # Save it
            filelist.append(fname)
        # Output
        return filelist

    def check_cache(self, flfc: str):
        r"""Check if large file is in local cache

        :Call:
            >>> status = repo.check_cache(flfc)
        :Inputs:
            *repo*: :class:`GitRepo`
                Interface to git repository
            *fname*: :class:`str`
                Name of file
        :Outputs:
            *status*: ``True`` | ``False``
                Whether file is present in local cache
        :Versions:
            * 2022-12-28 ``@ddalle``: v1.0
        """
        # Get info
        lfcinfo = self.read_lfc_file(flfc)
        # Check cache
        return self._check_cache(lfcinfo)

    def _check_cache(self, lfcinfo: dict):
        # Get cache file
        fhashabs = self._get_cachefile(lfcinfo)
        # Check if it's there
        return os.path.isfile(fhashabs)

    def _get_cachefile(self, lfcinfo: dict):
        # Get hash
        fhash = lfcinfo.get("sha256", lfcinfo.get("md5"))
        # Assert type
        assert_isinstance(fhash, str, "file hash")
        # Get path to cache folder
        cachedir = self.get_cachedir()
        # Get relative folder
        fhashpath = os.path.join(fhash[:2], fhash[2:])
        # Absolute path
        return os.path.join(cachedir, fhashpath)

   # --- LFC basics ---
    def make_cachedir(self):
        r"""Create large file cache folder if necessary

        :Call:
            >>> repo.make_cachedir()
        :Inputs:
            *repo*: :class:`GitRepo`
                Interface to git repository
        :Versions:
            * 2022-12-19 ``@ddalle``: v1.0
        """
        # Get name of cache folder
        lfcdir = self.get_lfcdir()
        cachedir = self.get_cachedir()
        # If either doesn't exist, create them
        for fdir in (lfcdir, cachedir):
            if not os.path.isdir(fdir):
                os.mkdir(fdir)

    def get_cachedir(self):
        r"""Get name of large file cache folder

        :Call:
            >>> fdir = repo.get_cachedir()
        :Inputs:
            *repo*: :class:`GitRepo`
                Interface to git repository
        :Outputs:
            *fdir*: :class:`str`
                Absolute path to large file cache
        :Versions:
            * 2022-12-19 ``@ddalle``: v1.0
            * 2022-12-22 ``@ddalle``: v1.1: bare repo omits ".lfc"
        """
        # Check for bare repo
        if self.bare:
            # Use gitdir/cache
            return os.path.join(self.gitdir, "cache")
        else:
            # Get extension
            ext = self.get_lfc_ext()
            # Get path to cache
            return os.path.join(self.gitdir, ext, "cache")

    def get_lfcdir(self):
        r"""Get path to large file root dir

        :Call:
            >>> fdir = repo.get_lfcdir()
        :Inputs:
            *repo*: :class:`GitRepo`
                Interface to git repository
        :Outputs:
            *fdir*: :class:`str`
                Path to LFC/DVC settings dir, ``.lfc`` or ``.dvc``
        :Versions:
            * 2022-12-19 ``@ddalle``: v1.0
        """
        # Get extension
        ext = self.get_lfc_ext()
        # Append to .git folder
        return os.path.join(self.gitdir, ext)

    @run_gitdir
    def get_lfc_ext(self, vdef=".lfc"):
        r"""Get name of large file utility

        :Call:
            >>> ext = repo.get_lfc_ext(vdef=".lfc")
        :Inputs:
            *repo*: :class:`GitRepo`
                Interface to git repository
            *vdef*: {``".lfc"``} | ``".dvc"``
                Preferred default if neither is present
        :Outputs:
            *ext*: ``".dvc"`` | ``".lfc"``
                Working extenion to use for large file stubs
        :Versions:
            * 2022-12-19 ``@ddalle``: v1.0
            * 2022-12-22 ``@ddalle``: v2.0; valid for bare repos
        """
        # Check for both folders
        lfc_dirs = self.ls_tree(".lfc", ".dvc", r=False)
        # Check candidates
        for ext in (".lfc", ".dvc"):
            # Check if folder is tracked or exists
            if ext in lfc_dirs or os.path.isdir(ext):
                # this version exists
                return ext
        # If reaching this point, use default
        return vdef

   # --- LFC file names ---
    def genr8_lfc_filename(self, fname: str, ext=None) -> str:
        r"""Produce name of large file stub

        :Call:
            >>> flfc = repo.genr8_lfc_filename(fname)
        :Inputs:
            *repo*: :class:`GitRepo`
                Interface to git repository
            *fname*: :class:`str`
                Name of file, either original file or metadata stub
            *ext*: {``None``} | ``".dvc"`` | ``".lfc"``
                Large file metadata stub file extension
        :Outputs:
            *flfc*: :class:`str`
                Name of large file metadata stub file
        :Versions:
            * 2022-12-21 ``@ddalle``: v1.0
        """
        # Get working extension
        if ext is None:
            ext = self.get_lfc_ext()
        # Get DVC file if needed
        if not fname.endswith(ext):
            fname += ext
        # Output
        return fname

    def genr8_lfc_ofilename(self, fname: str) -> str:
        r"""Produce name of original large file

        This strips the ``.lfc`` or ``.dvc`` extension if necessary.

        :Call:
            >>> forig = repo.genr8_lfc_ofilename(fname)
        :Inputs:
            *repo*: :class:`GitRepo`
                Interface to git repository
            *fname*: :class:`str`
                Name of file, either original file or metadata stub
        :Outputs:
            *forig*: :class:`str`
                Name of original large file w/o LFC extension
        :Versions:
            * 2022-12-21 ``@ddalle``: v1.0
        """
        # Get working extension
        ext = self.get_lfc_ext()
        # Get DVC file if needed
        if fname.endswith(ext):
            fname = fname[:-len(ext)]
        # Output
        return fname

    def _trunc8_fname(self, fname: str, n: int) -> str:
        return trunc8_fname(fname, n)

   # --- LFC init ---
    def lfc_init(self, **kw):
        r"""Initialize a git repo for Large File Control

        :Call:
            >>> repo.lfc_init()
        :Inputs:
            *repo*: :class:`GitRepo`
                Interface to git repository
        :Versions:
            * 2022-12-28 ``@ddalle``: v1.0
            * 2023-10-25 ``@ddalle``: v1.1; better double-call behavior
        """
        # Only activate in working repo
        self.assert_working()
        # Directly form LFC dir and config file
        lfcdir = os.path.join(self.gitdir, ".lfc")
        # Config file for LFC
        fcfg = os.path.join(lfcdir, "config")
        # .gitignore file for LFC
        fgitignore = os.path.join(lfcdir, ".gitignore")
        # Create LFC dir if needed
        self.make_cachedir()
        # Write .lfc/.gitignore
        if not os.path.isfile(fgitignore):
            with open(fgitignore, 'w') as fp:
                # Write three files to ignore
                fp.write("/cache\n")
                fp.write("/config.local\n")
                fp.write("/tmp")
        # Write *fcfg*
        if not os.path.isfile(fcfg):
            with open(fcfg, 'w') as fp:
                # Write initial config
                fp.write("[core]\n")
                fp.write("autostage = true\n")
                fp.write("check_update = false\n")
        # Add the new files
        self._add(fcfg)
        self._add(fgitignore)

   # --- LFC config ---
    def lfc_config_get(self, fullopt: str, vdef=None) -> str:
        r"""Get an option from the large file client configuration

        :Call:
            >>> val = repo.lfc_config_get(section, opt)
        :Inputs:
            *repo*: :class:`GitRepo`
                Interface to git repository
            *fullopt*: :class:`str`
                Name of LFC config section
            *opt*: :class:`str`
                Option in LFC config section to query
            *vdef*: {``None``} | :class:`object`
                Default value
        :Outputs:
            *val*: :class:`str`
                Raw value of LCF config option
        :Raises:
            * :class:`GitutilsKeyError` if either *section* or *opt* is
              missing from the LFC config (unless *vdef* is set)
        :Versions:
            * 2022-12-27 ``@ddalle``: v1.0
        """
        # Read LFC config
        config = self.make_lfc_config()
        # Split into section
        section, opt = self._split_fullopt(fullopt)
        # Check if section is present
        if section not in config.sections():
            raise GitutilsKeyError(
                "No large file config section '%s'" % section)
        # Check if option is present
        if opt not in config.options(section):
            # Check for default
            if vdef is not None:
                return vdef
            # Otherwise report an error
            raise GitutilsKeyError(
                "No option '%s' in large file config section '%s'" %
                (opt, section))
        # Get it
        return self._from_ini(config.get(section, opt))

    def get_lfc_autopull(self) -> int:
        r"""Get the LFC mode for auto-pull

        * ``0``: do not auto-pull files
        * ``1``: auto-pull all files
        * ``2``: auto-pull all mode-2 files (default)

        :Call:
            >>> mode = repo.get_lfc_autopull()
        :Inputs:
            *repo*: :class:`GitRepo`
                Interface to git repository
        :Outputs:
            *mode*: :class:`int`
                Files of LCF files to automatically push
        """
        return int(self.lfc_config_get("core.autopull", vdef=2))

    def get_lfc_autopush(self) -> int:
        r"""Get the LFC mode for auto-push

        * ``0``: do not auto-push files
        * ``1``: auto-push all files
        * ``2``: auto-push all mode-2 files (default)

        :Call:
            >>> mode = repo.get_lfc_autopush()
        :Inputs:
            *repo*: :class:`GitRepo`
                Interface to git repository
        :Outputs:
            *mode*: :class:`int`
                Files of LCF files to automatically push
        """
        return int(self.lfc_config_get("core.autopush", vdef=2))

    def _split_fullopt(self, fullopt: str):
        r"""Split full option name into section and option"""
        # Check for a dot
        if "." not in fullopt:
            raise GitutilsValueError(
                "Option spec '%s' must contain '.'" % fullopt)
        # Split into exactly two parts
        return fullopt.split(".", 1)

    def _print_lfc_config_get(self, fullopt: str):
        # Get option
        val = self.lfc_config_get(fullopt)
        # Print it
        print(val)

    def lfc_config_set(self, fullopt: str, val):
        r"""Set an LFC configuration setting

        :Call:
            >>> repo.lfc_config_set(section, opt, val)
        :Inputs:
            *repo*: :class:`GitRepo`
                Interface to git repository
            *fullopt*: :class:`str`
                Name of LFC config section
            *val*: :class:`object`
                Value to set (converted to :class:`str`)
        :Versions:
            * 2022-12-28 ``@ddalle``: v1.0
        """
        # Read LFC config
        config = self.make_lfc_config()
        # Split full option into section and option name
        section, opt = self._split_fullopt(fullopt)
        # Check if section is present
        if section not in config.sections():
            raise GitutilsKeyError(
                "No large file config section '%s'" % section)
        # Convert to string
        txt = self._to_ini(val)
        # Save it
        config.set(section, opt, txt)
        # Write it
        self.write_lfc_config(config)

   # --- LFC remote config ---
    def list_lfc_remotes(self) -> list:
        r"""List all large file remote names

        :Call:
            >>> remotenames = repo.list_lfc_remotes()
        :Inputs:
            *repo*: :class:`GitRepo`
                Interface to git repository
        :Outputs:
            *remotenames*: :class:`list`\ [:class:`str`]
        :Versions:
            * 2022-12-25 ``@ddalle``: v1.0
        """
        # Get config
        config = self.make_lfc_config()
        # Initialize output
        remotenames = []
        # Loop through sections
        for section in config.sections():
            # Check if it matches pattern
            match = REGEX_LFC_REMOTE_SECTION.fullmatch(section)
            # If it matches, save the name
            if match:
                remotenames.append(match.group("name"))
        # Output
        return remotenames

    def _print_lfc_remotes(self):
        # Loop through remotes
        for remote in self.list_lfc_remotes():
            # Get URL
            url = self.get_lfc_remote_url(remote)
            # Print
            print("%-8s: %s" % (remote, url))

    def rm_lfc_remote(self, remote: str):
        r"""Remove a large file client remote, if possible

        :Call:
            >>> repo.rm_lfc_remote(remote)
        :Inputs:
            *repo*: :class:`GitRepo`
                Interface to git repository
            *remote*: :class:`str`
                Name of large file remote
        :Outputs:
            *remotenames*: :class:`list`\ [:class:`str`]
        :Versions:
            * 2022-12-27 ``@ddalle``: v1.0
        """
        # Get config
        config = self.make_lfc_config()
        # Section name
        section = '\'remote "%s"\'' % remote
        # Check if section is present
        if section not in config.sections():
            raise GitutilsKeyError("No LFC remote named '%s'" % remote)
        # Delete it
        config.remove_section(section)
        # Write
        self.write_lfc_config(config)

    def set_lfc_remote(self, remote: str, url: str, **kw):
        r"""Add or set URL of an LFC remote

        :Call:
            >>> repo.set_lfc_remote(remote, url, **kw)
        :Inputs:
            *repo*: :class:`GitRepo`
                Interface to git repository
            *remote*: :class:`str`
                Name of LFC remote
            *url*: :class:`str`
                Path for LCF remote to point to
            *d*, *default*: ``True`` | {``False``}
                Also set *remote* as the default LFC remote
        :Versions:
            * 2022-12-25 ``@ddalle``: v1.0
            * 2024-09-16 ``@ddalle``: v1.1; offload _get_config_remote
        """
        # Get comfig
        config, section = self._get_config_remote(remote)
        # Add section if necessary
        if section not in config.sections():
            config.add_section(section)
        # Set URL
        config.set(section, "url", url)
        # Check for default
        if kw.get("d", kw.get("default", "")):
            # Set core.remote
            config.set("core", "remote", remote)
        # Write
        self.write_lfc_config(config)

    def set_lfc_remote_hosts(self, remote: str, *hosts: str, **kw):
        r"""Add or set list of host name patterns where remote is local

        :Call:
            >>> repo.set_lfc_remote_hosts(remote, *hosts, **kw)
        :Inputs:
            *repo*: :class:`GitRepo`
                Interface to git repository
            *remote*: :class:`str`
                Name of LFC remote
            *hosts*: :class:`tuple`\ [:class:`str`]
                List of hostname regular expressions
        :Versions:
            * 2024-09-16 ``@ddalle``: v1.0
        """
        # Get comfig
        config, section = self._get_config_remote(remote)
        # Set hosts
        config.set(section, "hosts", ' '.join(hosts))
        # Write
        self.write_lfc_config(config)

    def get_lfc_remote_url(self, remote: Optional[str] = None):
        r"""Get URL for a large file client remote

        :Call:
            >>> url = repo.get_lfc_remote_url(remote)
        :Inputs:
            *repo*: :class:`GitRepo`
                Interface to git repository
            *remote*: {``None``} | :class:`str`
                Optional explicit remote name
        :Outputs:
            *url*: ``None`` | :class:`str`
                Path to LFC remote, either local or SSH; ``None`` if
                *remote* not given and no default remote set
        :Versions:
            * 2022-12-22 ``@ddalle``: v1.0
            * 2023-03-17 ``@ddalle``: v1.1; remote -> local *url* check
            * 2024-09-16 ``@ddalle``: v1.2; add local hosts
            * 2026-10-16 ``@ddalle``: v1.3; ``None`` output if unset
        """
        # Resolve default
        remote = self.resolve_lfc_remote_name(remote)
        # Check for unresolved remote
        if remote is None:
            return None
        # Read settings
        config, section = self._get_config_remote(remote)
        # Check if remote is present
        if section not in config._sections:
            raise GitutilsKeyError(f"No settings for LFC remote '{remote}'")
        # Get path
        url = config._sections[section].get("url")
        # Ensure it worked
        assert_isinstance(url, str, "URL for LFC remote %s" % remote)
        # Split into parts
        host, path = shellutils.identify_host(url)
        # LFC remotes always stored as POSIX; convert to system path
        if host is None:
            path = path.replace('/', os.sep)
        # Check for relative URL or remote host that matches current
        if host is None and not os.path.isabs(path):
            # This won't work on a bare repo
            path = os.path.join(self.gitdir, path)
            # Get rid of ../..
            url = os.path.realpath(path)
        elif host is not None:
            # Apparent SSH, but check if host is current machine
            hosts = self.get_lfc_remote_hosts(remote)
            # Check if any of them match
            if len(hosts):
                # Use explicit list
                q = _check_hosts(hosts)
            else:
                # Use host name in URL
                q = _check_host(host) and os.path.isdir(path)
            # Don't use SSH in this case
            if q:
                url = path.replace("/", os.sep)
        # Output
        return url.rstrip("/")

    def get_lfc_remote_hosts(self, remote: str) -> list:
        r"""Get list of hosts on which *remote* is local

        :Call:
            >>> hosts = repo.get_lfc_remote_hosts(remote)
        :Inputs:
            *repo*: :class:`GitRepo`
                Interface to git repository
            *remote*: :class:`str`
                Name of remote
        :Outputs:
            *hosts*: :class:`list`\ [:class:`str`]
                List of hostname regular expressions
        :Versions:
            * 2024-09-16 ``@ddalle``: v1.0
        """
        # Read settings
        config, section = self._get_config_remote(remote)
        # Get hosts
        rawhosts = config._sections[section].get("hosts", "")
        # Split
        return rawhosts.split()

    def resolve_lfc_remote_name(self, remote: Optional[str] = None):
        r"""Resolve default LFC remote, if necessary

        :Call:
            >>> remotename = repo.resolve_lfc_remote_name(remote)
        :Inputs:
            *repo*: :class:`GitRepo`
                Interface to git repository
            *remote*: {``None``} | :class:`str`
                Optional explicit remote name
        :Outputs:
            *remotename*: ``None`` | :class:`str`
                Either *remote*, LFC setting for *core.remote*, or
                ``None`` if *remote* not given and *core.remote* unset
        :Versions:
            * 2022-12-22 ``@ddalle``: v1.0
            * 2026-10-16 ``@ddalle``: v1.1; fallback for unset remote
        """
        # If *remote* given, no checks
        if remote:
            return remote
        # Read settings
        config = self.make_lfc_config()
        # Get default remote, if any
        return config.get("core", "remote", fallback=None)

    def make_lfc_config(self):
        r"""Read large file client config file, or access current

        :Call:
            >>> config = repo.make_lfc_config()
        :Inputs:
            *repo*: :class:`GitRepo`
                Interface to git repository
        :Outputs:
            *config*: :class:`configparser.ConfigParser`
                Python interface to LFC configuration
        :Versions:
            * 2022-12-22 ``@ddalle``: v1.0
        """
        # Get config
        config = self.lfc_config
        # Check if already read
        if isinstance(config, ConfigParser):
            # On bare repos, nothing else to check
            if self.bare:
                return config
            # Path to config file
            fcfg = self.get_lfc_configfile()
            # Check time stamp
            if self._t_lfc_config >= os.path.getmtime(fcfg):
                # Config is up-to-date (or better)
                return config
        # Config is either empty or older than the config file
        config = self.read_lfc_config()
        # Save it
        self._t_lfc_config = time.time()
        self.lfc_config = config
        # Output
        return config

    def read_lfc_config(self):
        r"""Read large file client config file, even on bare repo

        :Call:
            >>> config = repo.read_lfc_config()
        :Inputs:
            *repo*: :class:`GitRepo`
                Interface to git repository
        :Outputs:
            *config*: :class:`configparser.ConfigParser`
                Python interface to LFC configuration
        :Versions:
            * 2022-12-22 ``@ddalle``: v1.0
        """
        # Get path to config file
        fcfg = self.get_lfc_configfile()
        # Initialize config itnerface
        config = ConfigParser()
        # Check if bare
        if self.bare:
            # Get contents of file
            contents = self.show(fcfg)
            # Read those as a string
            config.read_string(contents.decode("utf-8"))
        else:
            # Check for file
            assert_isfile(fcfg)
            # Read file
            config.read(fcfg)
        # Output
        return config

    def write_lfc_config(self, config):
        r"""Write current large file configuration to file

        :Call:
            >>> repo.write_lfc_config(config)
        :Inputs:
            *repo*: :class:`GitRepo`
                Interface to git repository
            *config*: :class:`configparser.ConfigParser`
                Python interface to LFC configuration
        :Versions:
            * 2022-12-27 ``@ddalle``: v1.0
        """
        # Do nothing on bare repo
        self.assert_working()
        # Get path to config file
        fcfg = self.get_lfc_configfile()
        # Write
        with open(fcfg, "w") as fp:
            config.write(fp)

    def get_lfc_configfile(self, ext=None):
        r"""Get name of LFC configuration file

        In a bare repo, this will return the path relative to the root,
        e.g. ``".lfc/config"``. In a working repo, it will return the
        absolute path.

        :Call:
            >>> fcfg = repo.get_lfc_configfile(ext=None)
        :Inputs:
            *repo*: :class:`GitRepo`
                Interface to git repository
            *ext*: {``None``} | ``".lfc"`` | ``".dvc"``
                Optional manual override for file extension
        :Outputs:
            *fcfg*: :class:`str`
                Name of large file client configuration
        :Versions:
            * 2022-12-20 ``@ddalle``: v1.0
            * 2022-12-28 ``@ddalle``: v1.1; optional *ext* input
        """
        # Get extension
        if ext is None:
            ext = self.get_lfc_ext()
        # Check if bare
        if self.bare:
            # Path relative to root
            return os.path.join(ext, "config")
        else:
            # Return absolute path
            return os.path.join(self.gitdir, ext, "config")

    def _get_config_remote(self, remote: str):
        r"""Get/create LFC config section for a given *remote*

        :Call:
            >>> config, section = repo._get_config_remote(remote)
        :Outputs:
            *config*: :class:`ConfigParser`
                Interace to current configuration
            *section*: :class:`str`
                name of section for remote *remote*
        """
        # Get comfig
        config = self.make_lfc_config()
        # Section name
        section = '\'remote "%s"\'' % remote
        # Return config and section name
        return config, section


def _check_host(host: str) -> bool:
    return socket.gethostname().startswith(host)


def _check_hosts(hosts: list) -> bool:
    # Get current hostname
    localhost = socket.gethostname()
    # Loop through hosts
    for host in hosts:
        # Check for match
        if re.fullmatch(host, localhost):
            return True
    # No matches
    return False


def _merge_caches(dvccache: str, lfccache: str):
    # Create new cache
    if not os.path.isdir(lfccache):
        os.mkdir(lfccache)
    # List the dvc cache
    cachesubs = os.listdir(dvccache)
    # Loop through those subs
    for p1 in cachesubs:
        # Construct .dvc/cache/{p1} and .lfc/cache/{p1}
        dvcpart = os.path.join(dvccache, p1)
        lfcpart = os.path.join(lfccache, p1)
        # Skip if it's a file (not a folder)
        if not os.path.isdir(dvcpart):
            continue
        # Check if destination exists
        if os.path.isdir(lfcpart):
            # In that case, loop through the contents of *p1* in .dvc
            for p2 in os.listdir(dvcpart):
                # Construct full paths
                p2dvc = os.path.join(dvcpart, p2)
                p2lfc = os.path.join(lfcpart, p2)
                # Move file if not already in .lfc/cache/
                if (not os.path.isfile(p2lfc)) and os.path.isfile(p2dvc):
                    # Status update
                    f1 = f"{p1}/{p2[:8]}"
                    print("{.dvc -> .lfc}/cache/" + f1)
                    # Move the file
                    os.rename(p2dvc, p2lfc)
        else:
            # Status update
            print("{.dvc -> .lfc}/cache/" + p1)
            # Move the whole folder if no conflict w/ .lfc/cache
            os.rename(dvcpart, lfcpart)


def _valid8n_mode(mode: Optional[int] = None):
    # Allow mode=None
    if mode is None:
        return
    # Otherwise only 1 | 2
    _valid8_mode(mode)


def _valid8_mode(mode: int = 1):
    # Check type
    assert_isinstance(mode, int, "LFC file mode")
    # Check value
    if mode not in (1, 2, 3):
        raise LFCValueError(
            f"Unknown LFC file mode {mode}; accepted values are: 1 | 2 | 3")


def copyfile(fsrc: str, ftarg: str):
    r"""Copy files while respecting local access control lists

    This is different from :func:`shutil.copyfile`, which will create
    *ftarg* with the same permissions as *fsrc*.

    :Call:
        >>> copyfile(fsrc, ftarg)
    :Inputs:
        *fsrc*: :class:`str`
            Name of file to copy
        *ftarg*: :class:`str`
            Name of destination file or folder
    """
    # Check if destination is a folder
    if os.path.isdir(ftarg):
        # Given folder; use same file name as *fsrc*
        dest = os.path.join(ftarg, os.path.basename(fsrc))
    else:
        # Already a file name
        dest = ftarg
    # Copy it; create file handle in order to respect ACLs
    with open(fsrc, 'rb') as f1:
        with open(dest, 'wb') as f2:
            shutil.copyfileobj(f1, f2)


def genr8_hash_large(fname: str, chunksize: int = MB):
    # Base name of file
    fbase = os.path.basename(fname)
    # Get file size
    fsize = os.path.getsize(fname)
    # One-line status update if STDOUT is not a terminal
    if not _stdout_is_tty():
        print(f"Hashing '{fbase}' ({fsize//MB} MB)")
    # Initalize hash
    h = hashlib.sha256()
    # Open file
    with open(fname, 'rb') as fp:
        # Open memory map
        # Use *access* (not *prot*) so this works on Windows, too
        with mmap.mmap(fp.fileno(), 0, access=mmap.ACCESS_READ) as mm:
            # Current size
            csize = 0
            # Loop
            for i in range(0, fsize, chunksize):
                # Get next chunk
                chunk = mm[i:i+chunksize]
                # Hash it
                h.update(chunk)
                # Update counters
                csize += len(chunk)
                # Progress indicators
                prog = (csize / fsize) * 100.0
                # Show it
                printf(
                    f"Hashing '{fbase}' "
                    f"{csize//MB}/{fsize//MB} MB ({prog:.2f}%)")
    # Output
    return h.hexdigest()


def printf(txt: str):
    # Only show in-place progress on interactive terminals
    if not _stdout_is_tty():
        return
    # Get terminal width
    w = shutil.get_terminal_size().columns - 1
    # Clear the line
    sys.stdout.write("\r%*s\r" % (w, ''))
    # Truncate the message
    msg = txt[:w]
    sys.stdout.write(msg)
    sys.stdout.flush()


def _stdout_is_tty() -> bool:
    r"""Check if STDOUT is currently connected to a terminal

    This is checked dynamically on each call (rather than at import
    time) so that redirected STDOUT and test environments behave
    correctly.

    :Call:
        >>> tty = _stdout_is_tty()
    :Outputs:
        *tty*: ``True`` | ``False``
            Whether STDOUT is an interactive terminal *right now*
    :Versions:
        * 2026-10-16 ``@ddalle``: v1.0
    """
    return hasattr(sys.stdout, "isatty") and sys.stdout.isatty()


def set_older(fname: str, newfile: str):
    r"""Set modification time of *fname* to be older than *newfile*

    :Call:
        >>> set_older(fname, newfile)
    :Inputs:
        *fname*: :class:`str`
            Name of file to (potentially) modify
        *newfile*: :class:`str`
            File to use as maximum modtime for *fname*
    """
    # Get mod times
    m1 = os.path.getmtime(fname)
    m2 = os.path.getmtime(newfile)
    # Check if modification needed
    if m1 >= m2:
        os.utime(fname, (m2 - 1, m2 - 1))


def set_readonly(fname: str) -> int:
    r"""Set a file to be read-only, POSIX or Windows

    :Call:
        >> st_mode = set_readonly(fname)
    :Inputs:
        *fname*: :class:`str`
            Name of file to modify
    :Outputs:
        *st_mode*: :class:`int`
            Updated permissions of *fname*
    """
    # Get current permissions
    current_perms = os.stat(fname).st_mode
    # Check os
    if os.name == "posix":
        perms = current_perms & (
            ~stat.S_IWUSR & ~stat.S_IWGRP & ~stat.S_IWOTH)
    else:  # pragma no cover
        perms = current_perms & ~stat.S_IWRITE
    # Set permissions
    os.chmod(fname, perms)
    # Return permissions
    return perms
