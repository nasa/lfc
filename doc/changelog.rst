LFC 1.6.0
===============

Bug fixes and improvements
---------------------------

* Updated vendored dependencies (``gitutils`` 1.2.3, ``shellutils`` 2.2.0).


LFC 1.5.0
===============

Bug fixes and improvements
---------------------------

* Fixed hangs that could occur when transferring many files at once, caused by
  the standard-output pipe of the SFTP subprocess filling up.


LFC 1.4.1
===============

Bug fixes and improvements
---------------------------

* Fixed dependency issues on Windows.


LFC 1.4.0
===============

New features
-----------------

* New command, ``lfc-clean``, which removes cache files that no longer have an
  active pointer in the repo.

Bug fixes and improvements
---------------------------

* Reading the URL of an unset default LFC remote now returns ``None`` instead
  of raising an exception.
* Added help messages for ``lfc-purge`` and ``lfc-uncache``.


LFC 1.3.1
===============

Bug fixes and improvements
---------------------------

* Progress indicators are now shown only if ``STDOUT`` is a terminal.


LFC 1.3.0
===============

New features
-----------------

* The ``lfc-status`` command gained a ``-s`` option that prints one line per
  file with a one-letter status code.

Bug fixes and improvements
---------------------------

* Added ``colorama`` to the install dependencies.


LFC 1.2.3
===============

New features
-----------------

* Added initial version of the ``lfc-status`` command, which shows modified
  large files and stray ignored files.


LFC 1.2.2
===============

Bug fixes and improvements
---------------------------

* Added a progress indicator to the file hasher for large files.


LFC 1.2.1
===============

New features
-----------------

* New file mode-3: the working file is just a link to a read-only copy in the
  local cache, so no second copy of the file is needed.


LFC 1.2.0
===============

New features
-----------------

* Several new commands, ``lfc-purge``, ``lfc-publish``, and ``lfc-uncache``
* The ``lfc-publish`` command combines ``lfc-add`` and ``lfc-push``.
* The ``lfc-purge`` command will delete working files and local cache files if
  that file is present in the remote cache.
* The ``lfc-uncache`` command deletes a file from the local cache but keeps the
  working large file; useful for very large file to avoid having to have two
  copies.


LFC 1.1.3
==============

New features
-----------------

* New command-line interface, mostly invisible to user
* CLI will now have an error if the user enters an unrecognized option
* User can also directly call executables such as ``lfc-show``
