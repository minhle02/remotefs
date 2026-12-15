import logging

_PACKAGE = "remotefilesystem"

# A library does not configure logging: the program that uses it adds handlers
# and sets levels. The NullHandler only keeps Python from printing
# "No handlers could be found" for this package.
logging.getLogger(_PACKAGE).addHandler(logging.NullHandler())


def get_logger(name : str = _PACKAGE) -> logging.Logger:
    return logging.getLogger(name)
