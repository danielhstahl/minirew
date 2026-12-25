"""Validation suite package (see README.md).

Being a package keeps ``conftest`` importable as the root ``tests/conftest.py``
for the rest of the suite; without ``__init__.py`` the two conftests would
collide under the single module name ``conftest``.
"""
