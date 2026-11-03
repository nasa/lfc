
# Standard library
import os
import sys
from subprocess import call

# Third-party
import testutils

# Local imports
from lfc.__main__ import main
from lfc.cli import (
    IERR_ARGS,
    IERR_CMD,
    lfc_clean,
    lfc_clone,
    lfc_config,
    lfc_remote,
    lfc_show
)
from lfc.lfcrepo import LFCRepo


# List of files to copy
REPO_NAME = "repo"
GIT_FILE = "sample.rst"
LFC_FILE = "rand0.dat"


# Test CLI functions
@testutils.run_sandbox(__file__)
def test_cli01():
    # Paths to working and bare repo
    sandbox = os.getcwd()
    barerepo = os.path.join(sandbox, f"{REPO_NAME}.git")
    remotecache = os.path.join(barerepo, "cache")
    # Create repo
    os.mkdir(REPO_NAME)
    # Enter the "repo" dir
    os.chdir(REPO_NAME)
    # Create some files
    with open(GIT_FILE, 'w') as fp:
        fp.write("A sample file\n")
    with open(LFC_FILE, 'wb') as fp:
        fp.write(os.urandom(128))
    # Initialize repo
    call(["git", "init"])
    # Initialize repo
    repo = LFCRepo()
    # Add a file
    repo.add(GIT_FILE)
    # Issue a commit
    repo.commit("Initial commit", a=True)
    # Initialize LFC
    repo.lfc_init()
    # Add a remote
    lfc_remote(argv=['lfc', "add", "hub", remotecache, '-d'])
    # Add a file with LFC
    repo.lfc_add(LFC_FILE)
    # Commit first file
    repo.commit("Add LFC file", a=True)
    # Remember original STDOUT
    sysstdout = sys.stdout
    # Redirect STDOUT
    fp = open("stdout", 'w')
    sys.stdout = fp
    # Run lfc-config get
    lfc_config(argv=['lfc-config', "get", "core.remote"])
    # Compare STDOUT to expectation
    fp.close()
    testutils.compare_files("stdout", "hub\n")
    # New STDOUT file
    fp = open("stdout", 'w')
    sys.stdout = fp
    # Run lfc-remote list
    lfc_remote(argv=['lfc-rmote', "list"])
    # Read STDOUT for expectation
    fp.close()
    stdout = open("stdout", 'r').read()
    # Test results (split on first colon only; Windows URLs have "C:")
    head, _, tail = stdout.strip().partition(":")
    assert head.strip() == "hub"
    assert tail.strip().replace("\\", "/") == remotecache.replace("\\", "/")
    # Restore original stdout
    sys.stdout = sysstdout
    # Invalid lfc_show() command
    ierr = lfc_show()
    assert ierr == IERR_ARGS


# Test more CLI functions
@testutils.run_sandbox(__file__, fresh=False)
def test_cli02():
    # Enter repo
    os.chdir(REPO_NAME)
    # Remember original STDOUT
    sysstdout = sys.stdout
    # Redirect STDOUT
    fp = open("stdout", 'w')
    sys.stdout = fp
    # Use main function to list files
    sys.argv = ["lfc", "ls-files"]
    ierr = main()
    assert ierr == 0
    # Compare STDOUT to target
    fp.close()
    stdout = open("stdout").read()
    assert stdout == f"{LFC_FILE}.lfc\n"
    # Restore original STDOUT
    sys.stdout = sysstdout
    # Run -h
    sys.argv = ["lfc", "ls-files", "-h"]
    ierr = main()
    assert ierr == 0
    # Run the help function
    sys.argv = ["lfc", "-h"]
    ierr = main()
    assert ierr == 0
    # Invalid subcommand
    sys.argv = ["lfc", "collect"]
    ierr = main()
    assert ierr == IERR_CMD
    # Test error catching
    cmd = ["lfc", "config", "get", "missingsection.name"]
    ierr = call([sys.executable, "-m"] + cmd)
    assert ierr


# Test more CLI functions
@testutils.run_sandbox(__file__, fresh=False)
def test_cli03():
    # Enter the test repo
    os.chdir(REPO_NAME)
    # Test lfc-show
    fp = open("stdout", 'wb')
    sys.stdout = fp
    # Use main function to run lfc-show
    sys.argv = ["lfc", "show", f"{LFC_FILE}.lfc"]
    ierr = main()
    assert ierr == 0
    # Close file and read STDOUT
    fp.close()
    stdout = open("stdout", "rb").read()
    # Read LFC file
    expected = open(LFC_FILE, 'rb').read()
    assert stdout == expected


# Test special separate CLI function
@testutils.run_sandbox(__file__, fresh=False)
def test_cli04():
    # Run clone command
    lfc_clone(argv=["lfc-clone", "repo", "copy"])
    # Test if repo is present
    assert os.path.isdir("copy")
    # Test for hooks
    fhook1 = os.path.join("copy", ".git", "hooks", "post-merge")
    fhook2 = os.path.join("copy", ".git", "hooks", "pre-push")
    assert os.path.isfile(fhook1)
    assert os.path.isfile(fhook2)


# Test lfc-clean
@testutils.run_sandbox(__file__, fresh=False)
def test_cli05():
    # Paths to remote cache and working repo
    sandbox = os.getcwd()
    barerepo = os.path.join(sandbox, f"{REPO_NAME}.git")
    remotecache = os.path.join(barerepo, "cache")
    # Create remote cache folder (parent of push target)
    os.makedirs(remotecache)
    # Enter the repo
    os.chdir(REPO_NAME)
    # Instantiate repo
    repo = LFCRepo()
    # Path to cache of tracked file (must survive lfc-clean)
    cachedir = repo.get_cachedir()
    fhash0 = repo.get_lfc_hash(LFC_FILE)
    fcache0 = os.path.join(cachedir, fhash0[:2], fhash0[2:])
    assert os.path.isfile(fcache0)
    # Create two files that will become cache orphans
    fname1 = "orphan1.dat"
    fname2 = "orphan2.dat"
    for fname in (fname1, fname2):
        with open(fname, 'wb') as fp:
            fp.write(os.urandom(128))
        # Add to LFC
        repo.lfc_add(fname)
    # Paths to their cache files
    fhash1 = repo.get_lfc_hash(fname1)
    fhash2 = repo.get_lfc_hash(fname2)
    fcache1 = os.path.join(cachedir, fhash1[:2], fhash1[2:])
    fcache2 = os.path.join(cachedir, fhash2[:2], fhash2[2:])
    assert os.path.isfile(fcache1)
    assert os.path.isfile(fcache2)
    # Push first orphan only, so second is not on remote
    repo.lfc_push(fname1)
    # Commit stubs of both orphans
    repo.commit("Add orphans", a=True)
    # Remove stubs and working files so the cache entries are orphans
    for fname in (fname1, fname2):
        os.remove(f"{fname}.lfc")
        os.remove(fname)
    repo.commit("Remove orphans", a=True)
    # Clean the cache (using default remote)
    lfc_clean(argv=["lfc-clean"])
    # Referenced file's cache file must survive
    assert os.path.isfile(fcache0)
    # Orphan that's on the remote must be deleted
    assert not os.path.isfile(fcache1)
    # Orphan that's not on the remote must survive
    assert os.path.isfile(fcache2)
    # Clean again with explicit remote, quietly
    lfc_clean(argv=["lfc-clean", "-r", "hub", "-q"])
    assert os.path.isfile(fcache0)
    assert os.path.isfile(fcache2)
    # Test the help message
    lfc_clean(argv=["lfc-clean", "-h"])
