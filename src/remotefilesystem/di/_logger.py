import logging
import sys

class _LoggerRegistry:
    loggers : dict[str, logging.Logger] = {}

    @classmethod
    def get_or_create(cls, name : str) -> logging.Logger:
        logger : logging.Logger | None = cls.loggers.get(name, None)
        if not logger:
            logger = logging.getLogger(name)
            cls.loggers[name] = logger
        return logger

def get_logger(name : str = "remotefilesystem") -> logging.Logger:
    package_logger = logging.getLogger("remotefilesystem")
    if not package_logger.handlers:
        handler = logging.StreamHandler(sys.stdout)
        handler.setFormatter(logging.Formatter(
            "%(asctime)s - %(name)s - %(levelname)s - %(message)s",
            datefmt="%Y-%m-%d %H:%M:%S",
        ))
        package_logger.addHandler(handler)
        package_logger.setLevel(logging.DEBUG)
    return logging.getLogger(name)
