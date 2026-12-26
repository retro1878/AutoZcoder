__version__ = "3.2.0.11"

from ._build import COMMIT as _commit

# empty in a source checkout; kept apart from __version__, which update checks parse
BUILD = "" if _commit.startswith("$") else _commit
